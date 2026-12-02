import json
import asyncio
import logging
import time
import re
from datetime import datetime
from typing import Optional, Union, List, Dict, Any
from langchain_openai import ChatOpenAI
from langchain_core.messages import SystemMessage, HumanMessage, ToolMessage, AIMessage
from mcp_manager import mcp_manager, SapCredentialRejected, is_sap_credential_error, sap_error_text
from artifacts import ARTIFACT_PROMPT, extract_and_build
from conversation import estimate_tokens, trim_history
from analysis_policy import (
    AnalysisState,
    classify_request,
    build_investigation_plan,
    record_tool_evidence,
    evaluate_evidence_sufficiency,
    build_retry_instruction,
    get_rag_budget,
    build_final_answer_contract,
)
from analysis_strategies import build_strategy_guidance
from evidence_validators import validate_evidence
from answer_quality import review_answer
from models import ChatRequest, ChatResponse, SourceReference, UsageStats
from config import settings

from fastapi import HTTPException
logger = logging.getLogger(__name__)

MCP_CONNECTOR_LABELS = {"sap": "SAP", "rag": "RAG Knowledge", "sql": "SQL Database", "email": "Email"}


def _raise_if_sap_credential_rejected(server_name: str, result) -> None:
    if server_name != "sap":
        return
    text = "\n".join(str(getattr(item, "text", "")) for item in (result.content or []))
    if not is_sap_credential_error(text):
        return
    failed = bool(result.is_error)
    if not failed:
        try:
            payload = json.loads(text)
            failed = isinstance(payload, dict) and (payload.get("success") is False or bool(payload.get("error")))
        except (TypeError, ValueError):
            pass
    if failed:
        raise SapCredentialRejected()


def _sap_credential_error(target: str | None) -> HTTPException:
    return HTTPException(
        status_code=428,
        detail={"code": "SAP_CREDENTIAL_INVALID", "target": target or ""},
    )

# Penanda yang membuat teks perlu dibersihkan sebelum ditampilkan. Selama
# tidak ada satu pun di dalamnya, potongan aliran dapat diteruskan apa adanya.
_PERLU_BERSIH = re.compile(r'<think|```|thinking process|let me think', re.IGNORECASE)
_THINK_OPEN = re.compile(r'<think(?:ing)?>', re.IGNORECASE)
_THINK_CLOSE = re.compile(r'</think(?:ing)?>', re.IGNORECASE)


def _clean_thinking_process(text: str) -> str:
    """Buang jejak penalaran internal model tanpa merusak isi jawaban.

    Versi sebelumnya memotong teks pada kemunculan pertama emoji (`text[text.find("📦"):]`)
    dan menghapus paragraf berbahasa Inggris dengan regex longgar. Selama jawaban
    selalu berupa laporan SAP berformat tetap hal itu jarang terlihat, tetapi untuk
    jawaban serbaguna (tabel, ringkasan, kode, teks campuran) pemotongan itu
    membuang isi yang sah. Sekarang yang dibuang hanya penanda penalaran yang eksplisit.
    """
    if not text:
        return ""

    # 1. Tag penalaran eksplisit dari model reasoning.
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'<thinking>.*?</thinking>', '', text, flags=re.DOTALL | re.IGNORECASE)
    # Tag pembuka tanpa penutup (respons terpotong).
    text = re.sub(r'<think(?:ing)?>.*\Z', '', text, flags=re.DOTALL | re.IGNORECASE)

    # 2. Preambul "Here's a thinking process: ..." sampai baris kosong pertama.
    text = re.sub(
        r"\A\s*(?:Here'?s? (?:a|my) thinking process|Let me think|Thinking process)\s*:.*?(?:\n\s*\n|\Z)",
        '',
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )

    # 3. Panggilan tool yang terlanjur ditulis sebagai teks (bukan function call).
    text = re.sub(r'```(?:abap|query|json)?\s*(?:sap__|rag__)\w+\s*\(.*?```', '', text, flags=re.DOTALL | re.IGNORECASE)

    return text.strip()


def select_relevant_skills(
    query: str,
    history: list,
    skills: list[dict],
    explicit_skill: str = None
) -> tuple[list[dict], list[dict]]:
    """Pemuatan Selektif Dinamis Skill SOP berdasarkan kata kunci prompt, riwayat, atau perintah eksplisit."""
    if not skills:
        return [], []

    q = (query or "").lower()
    if history:
        recent_texts = []
        for h in history[-2:]:
            c = h.get("content") if isinstance(h, dict) else getattr(h, "content", "")
            if c and isinstance(c, str):
                recent_texts.append(c.lower())
        if recent_texts:
            q = q + " " + " ".join(recent_texts)

    matched = []
    available_summaries = []

    for sk in skills:
        name = sk.get("name", "").lower()
        raw_tags = sk.get("tags") or ""
        tags = [t.strip().lower() for t in raw_tags.split(",") if t.strip()]

        is_match = False
        if explicit_skill:
            exp = explicit_skill.lower()
            if exp in name or any(exp == t or exp in t for t in tags):
                is_match = True
        else:
            if name in q:
                is_match = True
            else:
                for t in tags:
                    if len(t) <= 3:
                        if re.search(r'\b' + re.escape(t) + r'\b', q):
                            is_match = True
                            break
                    else:
                        if t in q:
                            is_match = True
                            break

        if is_match:
            matched.append(sk)
        else:
            available_summaries.append(sk)

    return matched, available_summaries


def _chunk_text(content) -> str:
    """Teks mentah dari satu potongan aliran, tanpa pembersihan apa pun.

    `_extract_text` tidak boleh dipakai per potongan: ia diakhiri `.strip()`,
    sehingga spasi di tepi setiap potongan hilang dan kata-kata menyatu —
    "Stok material SRRPAI" menjadi "StokmaterialSRRPAI". Regex pembersihnya juga
    mengasumsikan teks utuh, sehingga penanda yang terbelah antar potongan tidak
    dikenali. Pembersihan dilakukan sekali di akhir atas teks yang sudah lengkap.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict):
                parts.append(p.get("text") or p.get("content") or "")
        return "".join(parts)
    return str(content or "")


def _extract_text(content) -> str:
    """Ambil teks dari content AIMessage dan bersihkan dari teks pemikiran internal."""
    raw_text = ""
    if isinstance(content, str):
        raw_text = content
    elif isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict):
                parts.append(p.get("text") or p.get("content") or "")
        raw_text = "".join(parts)
    else:
        raw_text = str(content or "")
        
    return _clean_thinking_process(raw_text)

# Peran yang berhak menjalankan tool pengubah program.
PERAN_BOLEH_UBAH_PROGRAM = ("superadmin", "abaper")

# Kata kerja yang menandakan sebuah tool MENGUBAH sesuatu di SAP, bukan sekadar
# membaca. Daftar tool MCP dapat berubah tanpa sepengetahuan aplikasi, jadi
# yang dipakai adalah pola nama — dan bila ragu, tool DITOLAK untuk peran yang
# tidak berhak. Salah menolak hanya merepotkan; salah mengizinkan dapat
# mengubah program di sistem SAP.
#
# Dicocokkan sebagai KATA UTUH (token), bukan substring. Substring polos
# sebelumnya menolak tool BACA yang sekadar kebetulan memuat pola itu di
# tengah kata lain — get_commitment_report (commit), read_updates_log
# (update), search_exchange_rate (change), reset_password (set_) — sehingga
# permintaan analisis read-only pun ikut ditolak.
_POLA_UBAH = frozenset({
    "write", "create", "update", "modify", "change", "delete", "remove",
    "insert", "activate", "deactivate", "transport", "commit",
    "upload", "deploy", "rename", "set", "reset",
})
# Frasa dua kata: kedua tokennya harus berdampingan, bukan sekadar sama-sama
# ada — "execute" dan "run" saja terlalu umum di tool baca (execute_query,
# run_report) untuk dijadikan kata tunggal yang menolak.
_FRASA_UBAH = ("execute_abap", "run_abap")

# Tool infrastruktur/navigasi yang secara sengaja dikecualikan dari tebakan
# kata. "sql_set_active_server" berisi kata "set" — mengganti server SQL
# aktif untuk sesi ini, sama sekali bukan menulis data — tetapi tanpa
# pengecualian ini tool tersebut ikut tertolak dan jalur SQL macet total
# bagi peran yang tidak berhak ubah program, bukan cuma tool tulisnya.
_TOOL_DIKECUALIKAN = frozenset({"sql_set_active_server", "sql_list_servers"})

# Kata kerja pembuka pernyataan SQL yang mengubah data/skema. Tool SQL
# generik (mis. "sql_query") tidak menyebutkan baca atau tulis lewat
# namanya — isi pernyataannya sendiri yang menentukan, sehingga penebakan
# dari nama tool saja tidak cukup untuk jalur SQL.
_SQL_MUTASI_AWALAN = frozenset({
    "insert", "update", "delete", "drop", "alter", "truncate", "merge",
    "create", "grant", "revoke", "replace", "call", "exec", "execute",
})

# --- FUNCTION MODULE RFC/BAPI ---
#
# Tool gerbang RFC ("call_function") sengaja tetap tersedia untuk peran
# read-only: mayoritas pembacaan SAP justru lewat situ (RFC_READ_TABLE,
# BAPI_*_GETDETAIL). Yang menentukan boleh atau tidaknya adalah NAMA
# function module yang dipanggil, bukan nama tool-nya.
#
# MCPManager._is_mutation_bapi sengaja tidak dipakai di sini: fungsi itu
# mengatur auto-commit LUW dan hanya mengenali nama berawalan "BAPI_",
# sehingga penulis non-BAPI (SD_SALESDOCUMENT_CREATE, Z_POST_*, BDC_INSERT,
# RV_ORDER_POST) lolos. Memperlebarnya akan ikut mengubah perilaku
# auto-commit, jadi pemeriksaan otorisasi berdiri sendiri di sini.
#
# Dicocokkan sebagai AWALAN token, bukan kata utuh: SAP merangkai kata
# kerjanya ("CREATEFROMDAT2", "SAVEDATA", "GETLIST"), sehingga pencocokan
# kata utuh justru meleset.
_RFC_KATA_TULIS = (
    "create", "change", "post", "insert", "update", "delete", "modify",
    "save", "write", "cancel", "release", "confirm", "reverse", "commit",
    "rollback", "activate", "deactivate", "transport", "remove", "replace",
    "upload", "lock", "enqueue", "set",
)
# Kata kerja baca menang atas kata kerja tulis ketika keduanya muncul di
# token TERAKHIR — "CHANGEDOCUMENT_READ" dan "BAPI_CHANGEDOCUMENT_GETDETAIL"
# membaca riwayat perubahan, bukan mengubahnya.
_RFC_KATA_BACA = (
    "read", "get", "list", "display", "show", "check", "exist", "select",
    "find", "search", "detail", "info", "query", "count", "validate",
    "simulate", "test",
)


def _cocok_awalan(token: str, kata_kunci) -> bool:
    return any(token.startswith(k) for k in kata_kunci)


def rfc_mengubah_data(func_name: str) -> bool:
    """Tebak apakah sebuah function module RFC/BAPI mengubah data di SAP.

    Konvensi penamaan SAP menaruh kata kerja aksinya di TOKEN TERAKHIR
    (BAPI_<OBJEK>_<AKSI>), jadi token itu yang paling menentukan. Bila
    token terakhir netral (RFC_READ_TABLE → "TABLE",
    Z_POST_GOODS_MOVEMENT → "MOVEMENT") barulah seluruh token diperiksa,
    dan di situ kata tulis menang supaya penulis tidak lolos.
    """
    nama = (func_name or "").strip().lower()
    if not nama:
        return False
    token = [t for t in re.split(r"[^a-z0-9]+", nama) if t]
    if not token:
        return False

    terakhir = token[-1]
    if _cocok_awalan(terakhir, _RFC_KATA_BACA):
        return False
    if _cocok_awalan(terakhir, _RFC_KATA_TULIS):
        return True

    # Token terakhir netral: periksa seluruh token, tulis menang.
    if any(_cocok_awalan(t, _RFC_KATA_TULIS) for t in token):
        return True
    return False


def teks_sql_mengubah_data(text) -> bool:
    """Tebak apakah sebuah pernyataan SQL mengubah data/skema, dari kata
    kerja pembukanya.

    Diperiksa PER PERNYATAAN (dipisah titik koma), bukan hanya kalimat
    pertama — "SELECT 1; DROP TABLE x" tidak boleh lolos hanya karena
    dimulai dengan SELECT.

    Pernyataan berawalan WITH (CTE) diperiksa lebih longgar: kata kerja
    tulisnya bisa muncul setelah blok "AS (...)", bukan sebagai kata
    pertama — "WITH x AS (SELECT ...) INSERT INTO y ..." tetap menulis
    walau kalimatnya dibuka dengan WITH. Salah menolak di sini hanya
    merepotkan; salah mengizinkan bisa mengubah data produksi.
    """
    if not text:
        return False
    for pernyataan in str(text).split(";"):
        kata = re.findall(r"[a-zA-Z]+", pernyataan)
        if not kata:
            continue
        if kata[0].lower() in _SQL_MUTASI_AWALAN:
            return True
        if kata[0].lower() == "with" and any(k.lower() in _SQL_MUTASI_AWALAN for k in kata[1:]):
            return True
    return False


def tool_mengubah_program(tool_name: str) -> bool:
    """Tebak apakah sebuah tool mengubah objek di SAP/SQL."""
    nama = (tool_name or "")
    if nama in _TOOL_DIKECUALIKAN:
        return False
    # Sisipkan pemisah pada batas camelCase agar "getProgram" tertokenisasi
    # sama seperti "get_program".
    dinormalisasi = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", nama).lower()
    token = re.findall(r"[a-z0-9]+", dinormalisasi)
    if _POLA_UBAH.intersection(token):
        return True
    frasa = "_".join(token)
    return any(f in frasa for f in _FRASA_UBAH)


def _describe_tool(server: str, tool_name: str, args: dict = None, is_en: bool = False) -> str:
    """Terjemahkan pemanggilan tool menjadi keterangan yang dipahami pengguna secara ramah & natural."""
    name = (tool_name or "").lower()
    srv = (server or "").lower()

    if srv == "email" or "email" in name or "mail" in name:
        if "send" in name:
            return "Sending email…" if is_en else "Mengirim email…"
        if any(k in name for k in ("search", "list", "find", "filter", "inbox")):
            return "Searching recent emails…" if is_en else "Mencari email terbaru…"
        if any(k in name for k in ("read", "get", "body", "content")):
            return "Reading email content…" if is_en else "Membaca isi email…"
        if any(k in name for k in ("archive", "restore")):
            return "Accessing email archive…" if is_en else "Mengakses arsip email…"
        return "Checking emails…" if is_en else "Memeriksa email…"

    if srv == "rag" or "rag" in name or "doc" in name:
        if "answer" in name:
            return "Analyzing reference documents…" if is_en else "Menganalisis dokumen referensi…"
        return "Searching knowledge base & SOP…" if is_en else "Mencari di dokumen internal…"

    if srv in ("sql", "database") or "sql" in name:
        if any(k in name for k in ("query", "read", "select", "exec")):
            return "Querying database records…" if is_en else "Membaca data dari database…"
        if any(k in name for k in ("schema", "table", "column", "describe")):
            return "Checking database structure…" if is_en else "Memeriksa struktur database…"
        return "Processing database…" if is_en else "Memproses basis data…"

    # Server SAP
    table = ""
    if isinstance(args, dict):
        table = args.get("table") or args.get("table_name") or ""

    if "read_table" in name:
        if table:
            return f"Reading SAP table {table}…" if is_en else f"Membaca tabel {table} di SAP…"
        return "Reading SAP table data…" if is_en else "Membaca tabel data SAP…"
    if "program" in name or "source" in name:
        prog = ""
        if isinstance(args, dict):
            prog = args.get("program_name") or args.get("name") or ""
        if prog:
            return f"Inspecting ABAP program {prog}…" if is_en else f"Membaca kode program {prog}…"
        return "Reading ABAP program…" if is_en else "Membaca kode program ABAP…"
    if "function" in name or "rfc" in name or "bapi" in name:
        func = ""
        if isinstance(args, dict):
            func = args.get("function_name") or args.get("name") or ""
        if func:
            return f"Executing {func} in SAP…" if is_en else f"Menjalankan fungsi {func} di SAP…"
        return "Executing SAP function…" if is_en else "Menjalankan fungsi SAP…"
    if "search" in name:
        return "Searching data in SAP…" if is_en else "Mencari data di SAP…"
    return "Fetching data from SAP…" if is_en else "Mengambil data dari SAP…"



def _looks_like_vision_error(error: Exception) -> bool:
    """Tebak apakah kegagalan disebabkan lampiran gambar, bukan hal lain."""
    text = str(error).lower()
    markers = ("image", "vision", "multimodal", "image_url", "content type", "unsupported")
    return any(marker in text for marker in markers)


def _strip_images(messages: list) -> list:
    """Buang bagian gambar dari pesan, sisakan teksnya."""
    cleaned = []
    for message in messages:
        if isinstance(getattr(message, "content", None), list):
            text = " ".join(
                part.get("text", "")
                for part in message.content
                if isinstance(part, dict) and part.get("type") == "text"
            ).strip()
            cleaned.append(
                HumanMessage(content=(
                    text + "\n\n(Catatan: gambar tidak dapat diproses oleh model yang aktif; "
                    "jawab berdasarkan teks yang ada dan minta pengguna menjelaskan isi gambar "
                    "bila diperlukan.)"
                ))
            )
        else:
            cleaned.append(message)
    return cleaned


def _buat_llm(provider: str, model_name: str, sys_cfg: dict, max_tokens: int = 4096, temperature: float = None):
    """Buat instance ChatOpenAI sesuai provider ('nine_router' atau 'openrouter') dan model."""
    prov = (provider or "").lower().strip()
    extra_kwargs = {}
    if temperature is not None:
        extra_kwargs["temperature"] = temperature

    if prov in ("nine_router", "9router"):
        nine_router_base_url = sys_cfg.get("nine_router_base_url") or settings.nine_router_base_url or "http://192.168.88.83:20128/v1"
        nine_router_api_key = sys_cfg.get("nine_router_api_key") or settings.nine_router_api_key or "«redacted:sk-…»"
        return ChatOpenAI(
            model=model_name or sys_cfg.get("nine_router_model") or "ag/gemini-3.7-flash-medium",
            openai_api_key=nine_router_api_key,
            openai_api_base=nine_router_base_url,
            max_retries=1,
            max_tokens=max_tokens,
            **extra_kwargs,
        )
    elif prov in ("local_llm", "local", "ollama"):
        local_base_url = sys_cfg.get("local_llm_base_url") or getattr(settings, "local_llm_base_url", "http://192.168.1.166:11434/v1")
        local_api_key = sys_cfg.get("local_llm_api_key") or getattr(settings, "local_llm_api_key", "") or "ollama"
        return ChatOpenAI(
            model=model_name or sys_cfg.get("local_llm_model") or "qwen3.8:latest",
            openai_api_key=local_api_key,
            openai_api_base=local_base_url,
            max_retries=1,
            max_tokens=max_tokens,
            **extra_kwargs,
        )
    elif prov == "openrouter":
        openrouter_api_key = sys_cfg.get("openrouter_api_key") or settings.openrouter_api_key
        if not openrouter_api_key or openrouter_api_key == "your_openrouter_api_key_here":
            return None
        return ChatOpenAI(
            model=model_name or "openrouter/free",
            openai_api_key=openrouter_api_key,
            openai_api_base="https://openrouter.ai/api/v1",
            default_headers={
                "HTTP-Referer": "https://github.com/bud1purwanto/SAP-AI-Assistant",
                "X-Title": "SAP AI Assistant",
            },
            max_retries=1,
            max_tokens=max_tokens,
            **extra_kwargs,
        )
    return None


async def _noop_progress(**kwargs):
    """Penerima progres bawaan untuk pemanggil yang tidak memerlukannya."""


LEVEL_PERSONA_GUIDES = {
    "staff": "Fokus pada panduan teknis operasional harian, kepatuhan SOP rinci, instruksi kerja langkah demi langkah (step-by-step), dan akurasi eksekusi data transaksi SAP.",
    "leader": "Fokus pada koordinasi operasional tim, validasi transaksi bisnis SAP, monitoring kelancaran alur kerja, penanganan kendala harian (troubleshooting), dan eskalasi terstruktur.",
    "manager": "Fokus pada ringkasan eksekutif (executive summary), analisa indikator kinerja (KPI), manajemen risiko bisnis, pertimbangan strategis / budgeting, dan rekomendasi efisiensi proses.",
}


async def process_chat(chat_req: ChatRequest, user_role: Union[str, list, None] = "user", user_persona: str = "",
                       username: str = "Guest", on_progress=None, on_token=None, division_code: Optional[str] = None,
                       job_level: Optional[str] = "staff", oidc_sub: Optional[str] = None) -> ChatResponse:
    from auth import set_dashboard_user_id, set_dashboard_username
    if oidc_sub:
        set_dashboard_user_id(oidc_sub)
    if username:
        set_dashboard_username(username)

    # 0.0 Penanganan Cepat Perintah Slash (Slash Commands)
    raw_message = (chat_req.message or "").strip()
    raw_lower = raw_message.lower()
    is_en = getattr(chat_req, "language", "id") == "en"

    # Status terkunci berasal dari katalog akses dashboard yang sudah dilihat UI.
    rag_requested = bool(re.match(r"^/(?:sop|rag|doc|kb)(?:\s|$)", raw_message, re.IGNORECASE))
    rag_requested = rag_requested or (chat_req.active_server or "").lower() == "rag"
    rag_requested = rag_requested or bool(re.search(
        r"\b(rag|sop|knowledge(?:\s*base)?|kb|dokumen(?:\s+internal)?|basis\s*pengetahuan|panduan|pedoman|blueprint|manual|kebijakan|prosedur)\b",
        raw_message,
        re.IGNORECASE
    ))
    if rag_requested and "rag" in chat_req.locked_connectors:
        return ChatResponse(
            reply=(
                "You don't have access to RAG Knowledge yet. Open the MCP connector menu, "
                "select the locked RAG Knowledge connection, and request access from a superadmin. "
                "Once approved, try your request again."
                if is_en else
                "Anda belum memiliki akses ke RAG Knowledge. Buka menu konektor MCP, "
                "pilih RAG Knowledge yang terkunci, lalu ajukan permintaan akses kepada superadmin. "
                "Setelah disetujui, ulangi permintaan Anda."
            ),
            sources=[],
        )

    if raw_lower in ("/", "/help", "/?", "/menu", "/commands", "/command"):
        roles_list = [user_role] if isinstance(user_role, str) else list(user_role or ["user"])
        user_roles_lower = [str(r).lower() for r in roles_list]
        is_admin_or_dev = any(r in user_roles_lower for r in ("superadmin", "admin", "developer", "it", "basis"))
        servers_row_id = "| `/servers` | Cek status live gateway MCP (SAP, RAG, SQL, Mail) | `/servers` |\n" if is_admin_or_dev else ""
        servers_row_en = "| `/servers` | Check live status of MCP gateways (SAP, RAG, SQL, Mail) | `/servers` |\n" if is_admin_or_dev else ""
        reply_md = (
            "### 🧭 Slash Commands Guide\n\n"
            "You can use slash commands (`/`) to quickly access features, documents, and system automation:\n\n"
            "| Command | Function | Example Usage |\n"
            "| :--- | :--- | :--- |\n"
            "| `/sop <topic>` | Search technical guides & internal SOP procedures | `/sop material reject handling` |\n"
            "| `/email <instruction>` | Draft and format official business email reports | `/email to:spv@company.com subject:PO Summary` |\n"
            "| `/export <format>` | Export last data table to Excel or CSV file | `/export excel` or `/export csv` |\n"
            "| `/summary` | Summarize current chat discussion into a 3-point memo | `/summary` |\n"
            "| `/skills` | Display catalog of active SOP domain skill modules | `/skills` |\n"
            "| `/quota` | Check daily token consumption & account details | `/quota` |\n"
            f"{servers_row_en}"
            "| `/modes` | List AI reasoning modes & step limits | `/modes` |\n"
            "| `/clear` | Clear active conversation and start a new session | `/clear` |\n"
            "| `/help` | Display this command guide | `/help` |\n\n"
            "💡 *Tip: Simply type `/` in the chat input to automatically open the interactive command popover.*"
        ) if is_en else (
            "### 🧭 Panduan Pintasan Perintah (*Slash Commands*)\n\n"
            "Anda dapat menggunakan perintah garis miring (`/`) untuk mengakses fitur, dokumen, dan otomasi sistem secara cepat:\n\n"
            "| Perintah | Fungsi | Contoh Penggunaan |\n"
            "| :--- | :--- | :--- |\n"
            "| `/sop <topik>` | Cari panduan teknis & prosedur dari dokumen SOP internal | `/sop cara cancel order slitting` |\n"
            "| `/email <instruksi>` | Susun draf & kirim email resmi laporan bisnis | `/email to:spv@company.com subject:Rekap PO` |\n"
            "| `/export <format>` | Ekspor tabel data terakhir ke file Excel / CSV | `/export excel` atau `/export csv` |\n"
            "| `/summary` | Rangkum diskusi chat menjadi memo eksekutif 3 poin | `/summary` |\n"
            "| `/skills` | Tampilkan katalog modul keahlian & SOP domain aktif | `/skills` |\n"
            "| `/quota` | Periksa pemakaian token harian & informasi akun | `/quota` |\n"
            f"{servers_row_id}"
            "| `/modes` | Daftar mode penalaran AI & batas iterasi langkah | `/modes` |\n"
            "| `/clear` | Membersihkan percakapan aktif dan memulai sesi baru | `/clear` |\n"
            "| `/help` | Menampilkan panduan bantuan perintah ini | `/help` |\n\n"
            "💡 *Tips: Cukup ketikkan `/` pada kolom pesan untuk memunculkan menu perintah interaktif secara otomatis.*"
        )
        if on_token:
            await on_token(reply_md)
        if on_progress:
            try:
                await on_progress(stage="done", label="Completed" if is_en else "Selesai", step=1, max_steps=1)
            except Exception:
                pass
        return ChatResponse(reply=reply_md, sources=[])

    if raw_lower in ("/skills", "/skill", "/help skills"):
        from database import get_skills
        active_skills = get_skills(enabled_only=True)
        rows_md = []
        for sk in active_skills:
            tags_disp = f"`{sk.get('tags')}`" if sk.get("tags") else "*-*"
            rows_md.append(f"| **{sk['name']}** | {tags_disp} | {sk.get('description') or '-'} |")
        table_str = "\n".join(rows_md) if rows_md else ("| No active skills found | - | - |" if is_en else "| Belum ada skill aktif | - | - |")

        reply_md = (
            "### 📚 Active SOP & Domain Skills Catalog\n\n"
            "Here are the active technical domain skills & SOP modules registered in the system:\n\n"
            "| Skill Module | Keywords / Tags | Brief Description |\n"
            "| :--- | :--- | :--- |\n"
            f"{table_str}\n\n"
            "💡 **How to Use Skills:**\n"
            "1. **Automatic (*Smart Matching*)**: Ask directly (e.g., *'how to cancel slit roll'*, *'create zrep program'*). The system auto-matches relevant keywords.\n"
            "2. **Explicit**: Prefix your prompt with `/skill <module_name> <question>` (e.g., `/skill pp how to cancel slitting order?`)."
        ) if is_en else (
            "### 📚 Modul Panduan Keahlian & SOP Aktif (*Skills Catalog*)\n\n"
            "Berikut adalah modul keahlian & SOP teknis yang terdaftar di sistem:\n\n"
            "| Modul Keahlian | Kata Kunci / Tags | Deskripsi Ringkas |\n"
            "| :--- | :--- | :--- |\n"
            f"{table_str}\n\n"
            "💡 **Cara Menggunakan Skill:**\n"
            "1. **Otomatis (*Smart Matching*)**: Ajukan pertanyaan langsung (misal: *'cara cancel slit roll'*, *'buatkan program zrep'*). Sistem otomatis mendeteksi kata kunci dari tag di atas dan memuat panduan SOP terkait secara selektif.\n"
            "2. **Eksplisit**: Awali pesan Anda dengan `/skill <nama_modul> <pertanyaan>` (contoh: `/skill pp bagaimana prosedur pembatalan order slitting?` atau `/skill mm tolong rekap format po valid`)."
        )
        if on_token:
            await on_token(reply_md)
        if on_progress:
            try:
                await on_progress(stage="done", label="Completed" if is_en else "Selesai", step=1, max_steps=1)
            except Exception:
                pass
        return ChatResponse(reply=reply_md, sources=[])

    if raw_lower in ("/quota", "/kuota", "/me", "/status kuota"):
        from database import get_system_config, get_token_usage
        sys_cfg = get_system_config()
        limit_enabled = bool(sys_cfg.get("token_limit_enabled"))
        roles_list = [user_role] if isinstance(user_role, str) else (user_role or ["user"])
        roles_disp = ", ".join(roles_list) if roles_list else "user"

        token_today = 0
        limit_hari = int(sys_cfg.get("token_limit_per_day", 100000))
        # Mengasumsikan user_id tersedia dalam scope
        user_id = getattr(chat_req, "user_id", username)
        if not is_unlimited and user_id:
            token_today = get_token_usage(user_id=user_id, period="today")
        sisa = max(0, limit_hari - token_today) if not is_unlimited else "∞ Unlimited"

        roles_disp = ", ".join(f"`{r}`" for r in roles_list)
        limit_disp = "Tanpa Batas (*Unlimited*)" if is_unlimited else f"{limit_hari:,} token/hari"
        used_disp = f"{token_today:,} token" if not is_unlimited else "Tidak dibatasi"
        sisa_disp = "∞ Unlimited" if is_unlimited else f"{sisa:,} token"

        reply_md = (
            "### 👤 Informasi Akun & Kuota Pemakaian\n\n"
            f"- **Peran (*Roles*)**: {roles_disp}\n"
            f"- **Batas Kuota Harian**: {limit_disp}\n"
            f"- **Pemakaian Hari Ini**: {used_disp}\n"
            f"- **Sisa Kuota Tersedia**: **{sisa_disp}**\n\n"
            f"💡 *Sistem reset kuota token harian berjalan otomatis setiap pukul 00:00 WIB.*"
        )
        if on_token:
            await on_token(reply_md)
        if on_progress:
            try:
                await on_progress(stage="done", label="Selesai", step=1, max_steps=1)
            except Exception:
                pass
        return ChatResponse(reply=reply_md, sources=[])

    if raw_lower in ("/modes", "/mode"):
        from database import get_modes_for_role
        roles_list = [user_role] if isinstance(user_role, str) else (user_role or ["user"])
        modes = get_modes_for_role(roles_list)
        rows_md = []
        for m in modes:
            default_badge = (" *(Default)*" if is_en else " *(Bawaan)*") if m.get("is_default") else ""
            iters = m.get("max_iterations") or 15
            unit = "steps" if is_en else "langkah"
            rows_md.append(f"| **{m.get('name')}{default_badge}** | `{m.get('code')}` | {iters} {unit} | {m.get('description') or '-'} |")
        table_str = "\n".join(rows_md) if rows_md else ("| No active modes available | - | - | - |" if is_en else "| Belum ada mode aktif | - | - | - |")
        reply_md = (
            "### ⚡ Available AI Reasoning Modes\n\n"
            "Here are the reasoning modes available for your account role:\n\n"
            "| Mode Name | Code | Max Iterations | Description |\n"
            "| :--- | :--- | :--- | :--- |\n"
            f"{table_str}\n\n"
            "💡 *You can select your active mode directly from the mode dropdown next to the chat input.*"
        ) if is_en else (
            "### ⚡ Mode Penalaran AI yang Tersedia\n\n"
            "Berikut adalah mode percakapan yang dapat digunakan untuk peran akun Anda:\n\n"
            "| Nama Mode | Kode | Batas Iterasi | Penjelasan |\n"
            "| :--- | :--- | :--- | :--- |\n"
            f"{table_str}\n\n"
            "💡 *Anda dapat memilih mode yang aktif langsung dari pemilih mode di samping input percakapan.*"
        )
        if on_token:
            await on_token(reply_md)
        if on_progress:
            try:
                await on_progress(stage="done", label="Completed" if is_en else "Selesai", step=1, max_steps=1)
            except Exception:
                pass
        return ChatResponse(reply=reply_md, sources=[])

    if raw_lower in ("/servers", "/server", "/status"):
        roles_list = [user_role] if isinstance(user_role, str) else list(user_role or ["user"])
        user_roles_lower = [str(r).lower() for r in roles_list]
        is_admin_or_dev = any(r in user_roles_lower for r in ("superadmin", "admin", "developer", "it", "basis"))
        if not is_admin_or_dev:
            reply_md = (
                "🔒 **Access Restricted**\n\n"
                "The `/servers` command is reserved for System Administrators and IT Technical Specialists.\n\n"
                "💡 *Please contact your IT administrator if you require gateway or server connectivity details.*"
            ) if is_en else (
                "🔒 **Akses Terbatas**\n\n"
                "Perintah `/servers` hanya dapat diakses oleh Administrator Sistem dan Tim Teknis IT.\n\n"
                "💡 *Silakan hubungi administrator IT Anda jika memerlukan informasi status gateway server.*"
            )
            if on_token:
                await on_token(reply_md)
            if on_progress:
                try:
                    await on_progress(stage="done", label="Completed" if is_en else "Selesai", step=1, max_steps=1)
                except Exception:
                    pass
            return ChatResponse(reply=reply_md, sources=[])

        st = await mcp_manager.check_servers_status()
        rows_md = []
        for sid, sinfo in st.items():
            st_badge = "🟢 Online" if sinfo.get("online") else (("⚪ Disabled" if is_en else "⚪ Nonaktif") if sinfo.get("status") == "disabled" else "🔴 Offline")
            tools_cnt = sinfo.get("tool_count", sinfo.get("tools_count", 0))
            tools_label = "tools" if is_en else "tool"
            rows_md.append(f"| **{sinfo.get('name', sid)}** | `{sid}` | {st_badge} | {tools_cnt} {tools_label} |")
        table_str = "\n".join(rows_md) if rows_md else ("| No gateway servers detected | - | - | - |" if is_en else "| Tidak ada server terdeteksi | - | - | - |")
        reply_md = (
            "### 🖥️ Live MCP Gateway & Server Status\n\n"
            "Here is the current connectivity and health status of connected MCP gateways and databases:\n\n"
            "| Gateway Server | ID | Status | Tool Count |\n"
            "| :--- | :--- | :--- | :--- |\n"
            f"{table_str}\n\n"
            "💡 *If any server is offline or disabled, please check server logs or contact System Administration.*"
        ) if is_en else (
            "### 🖥️ Status Konektivitas Gateway Server MCP\n\n"
            "Berikut adalah status terkini gateway MCP dan database yang terhubung:\n\n"
            "| Gateway Server | ID | Status | Jumlah Tool |\n"
            "| :--- | :--- | :--- | :--- |\n"
            f"{table_str}\n\n"
            "💡 *Jika ada server yang offline atau nonaktif, hubungi Administrator sistem.*"
        )
        if on_token:
            await on_token(reply_md)
        if on_progress:
            try:
                await on_progress(stage="done", label="Completed" if is_en else "Selesai", step=1, max_steps=1)
            except Exception:
                pass
        return ChatResponse(reply=reply_md, sources=[])

    if raw_lower in ("/clear", "/reset"):
        reply_md = "🧹 **Percakapan telah dibersihkan.**\n\nSesi percakapan baru telah dimulai. Silakan ajukan pertanyaan baru atau ketik `/help` untuk panduan."
        if on_token:
            await on_token(reply_md)
        if on_progress:
            try:
                await on_progress(stage="done", label="Selesai", step=1, max_steps=1)
            except Exception:
                pass
        return ChatResponse(reply=reply_md, sources=[])

    # Panduan singkat jika perintah action dipanggil tanpa parameter
    if raw_lower in ("/sop", "/rag", "/doc", "/kb"):
        reply_md = (
            "### 📖 Pencarian Dokumen SOP & Knowledge Base Perusahaan\n\n"
            "Gunakan perintah `/sop` atau `/rag` diikuti topik atau prosedur yang ingin Anda cari dalam dokumen internal perusahaan.\n\n"
            "**Contoh Penggunaan:**\n"
            "- `/sop cara pembatalan order produksi slitting`\n"
            "- `/sop penanganan material reject di gudang`\n"
            "- `/rag ketentuan release strategy purchase order`\n\n"
            "💡 *Asisten akan memfokuskan pencarian ke basis pengetahuan dokumen PDF/SOP resmi perusahaan dan mencantumkan sitasi dokumen.*"
        )
        if on_token:
            await on_token(reply_md)
        if on_progress:
            try:
                await on_progress(stage="done", label="Selesai", step=1, max_steps=1)
            except Exception:
                pass
        return ChatResponse(reply=reply_md, sources=[])

    if raw_lower in ("/email", "/mail", "/sendemail", "/kirimemail"):
        reply_md = (
            "### ✉️ Pembuatan Draf & Pengiriman Email Perusahaan\n\n"
            "Gunakan perintah `/email` untuk menyusun draf email bisnis formal atau rekapitulasi data operasional.\n\n"
            "**Contoh Penggunaan:**\n"
            "- `/email to:supervisor@company.com subject:Rekap Order Produksi Slitting`\n"
            "- `/email to:supplier@vendor.com subject:Konfirmasi Jadwal Kirim Bahan Baku`\n"
            "- `/email buatkan draf email permohonan approval PR urgent ke manager`\n\n"
            "💡 *Protokol Keamanan: AI akan menyajikan draf lengkap (Kepada, CC, Subjek, Isi) untuk Anda periksa terlebih dahulu sebelum instruksi pengiriman dijalankan.*"
        )
        if on_token:
            await on_token(reply_md)
        if on_progress:
            try:
                await on_progress(stage="done", label="Selesai", step=1, max_steps=1)
            except Exception:
                pass
        return ChatResponse(reply=reply_md, sources=[])

    if raw_lower in ("/export", "/ekspor"):
        reply_md = (
            "### 📥 Ekspor Data Tabel & Laporan Percakapan\n\n"
            "Gunakan perintah `/export` untuk mengonversi data tabel dari percakapan saat ini menjadi berkas unduhan.\n\n"
            "**Pilihan Format:**\n"
            "- `/export excel` : Menyimpan data tabel terakhir ke format spreadsheet (.xlsx / CSV)\n"
            "- `/export csv` : Menyimpan data tabel dalam format CSV siap olah\n"
            "- `/export markdown` : Menyimpan rangkuman dokumen dalam format Markdown (.md)\n\n"
            "💡 *Asisten akan mengemas data menjadi artifact berkas yang dapat langsung diunduh.*"
        )
        if on_token:
            await on_token(reply_md)
        if on_progress:
            try:
                await on_progress(stage="done", label="Selesai", step=1, max_steps=1)
            except Exception:
                pass
        return ChatResponse(reply=reply_md, sources=[])

    # Transformasi Cerdas Prompt Berbasis Perintah Garis Miring (Smart Directives)
    explicit_skill_keyword = None
    m_exp = re.match(r'^/skill\s+(\w+)\s+(.*)$', raw_message, re.IGNORECASE | re.DOTALL)
    if m_exp:
        explicit_skill_keyword = m_exp.group(1).strip()
        chat_req.message = m_exp.group(2).strip()

    m_sop = re.match(r'^/(?:sop|rag|doc|kb)\s+(.+)$', raw_message, re.IGNORECASE | re.DOTALL)
    if m_sop:
        sop_query = m_sop.group(1).strip()
        # Pengguna kadang menempelkan perintah dua kali, misalnya
        # "/sop /sop Nama Dokumen.doc". Kirim hanya nama/topik ke RAG.
        while re.match(r'^/(?:sop|rag|doc|kb)\s+', sop_query, re.IGNORECASE):
            sop_query = re.sub(r'^/(?:sop|rag|doc|kb)\s+', '', sop_query, count=1, flags=re.IGNORECASE).strip()
        chat_req.message = (
            "[INSTRUKSI SISTEM KHUSUS: Pengguna meminta pencarian khusus dokumen SOP & basis pengetahuan (RAG Knowledge Base) internal perusahaan. "
            "Prioritaskan penggunaan tool RAG / search_knowledge_base untuk mencari dokumen SOP resmi. "
            "Sertakan nama dokumen resmi, nomor SOP, atau nomor bagian yang relevan dalam jawaban Anda.]\n\n"
            f"Pertanyaan Pengguna: {sop_query}"
        )

    m_email = re.match(r'^/(?:email|mail)\s+(.+)$', raw_message, re.IGNORECASE | re.DOTALL)
    if m_email:
        email_query = m_email.group(1).strip()
        chat_req.message = (
            "[INSTRUKSI SISTEM KHUSUS: Pengguna meminta penyusunan draf email bisnis resmi perusahaan. "
            "Susun draf email formal dengan struktur: Kepada (To), Tembusan (CC bila ada), Subjek (Subject), dan Isi Surat (Body). "
            "Gunakan gaya bahasa bisnis profesional. Tampilkan draf lengkap kepada pengguna untuk peninjauan dan konfirmasi sebelum instruksi kirim dieksekusi.]\n\n"
            f"Instruksi Email: {email_query}"
        )

    m_export = re.match(r'^/(?:export|ekspor)\s*(.*)$', raw_message, re.IGNORECASE | re.DOTALL)
    if m_export and m_export.group(1).strip():
        export_fmt = m_export.group(1).strip()
        chat_req.message = (
            f"[INSTRUKSI SISTEM KHUSUS: Pengguna meminta ekspor data tabel atau rangkuman dari sesi percakapan saat ini ke format '{export_fmt}'. "
            "Ekstrak data tabel relevan dari konteks percakapan secara akurat dan sajikan sebagai berkas unduhan artifact sap-artifact lengkap.]"
        )

    if raw_lower in ("/summary", "/rekap", "/ringkasan"):
        chat_req.message = (
            "[INSTRUKSI SISTEM KHUSUS: Buatkan ringkasan eksekutif (*Executive Summary*) dari seluruh pembahasan dalam percakapan saat ini. "
            "Sajikan secara padat dan terstruktur dengan format: "
            "1. **Pokok Permasalahan / Topik Diskusi**\n"
            "2. **Fakta Data & Temuan Sistem**\n"
            "3. **Rekomendasi Tindak Lanjut & Action Items**]"
        )

    # 0. Resolusi Mode Chat & Batas Iterasi
    from database import (
        get_system_config,
        get_chat_mode_by_code,
        get_default_chat_mode,
        get_modes_for_role,
        get_modes_for_user,
    )
    sys_cfg = get_system_config()

    current_username = username
    chat_modes_enabled = sys_cfg.get("chat_modes_enabled", True)
    active_mode = None
    mode_downgraded = False
    if chat_modes_enabled and chat_req.mode:
        target = get_chat_mode_by_code(chat_req.mode)
        if target and target.get("enabled"):
            # Periksa ketersediaan mode untuk user (superadmin selalu diizinkan, user overrides, dan role template)
            roles_for_mode = [user_role] if isinstance(user_role, str) else (user_role or ["user"])
            is_superadmin = any(str(r).lower() in ("superadmin", "admin") for r in roles_for_mode)
            if is_superadmin:
                mode_available = True
            elif username and str(username).lower() != "guest":
                user_modes = get_modes_for_user(username, roles_for_mode)
                mode_available = any(m["code"] == target["code"] and m.get("available") for m in user_modes)
            else:
                mode_available = any(m["code"] == target["code"] and m.get("available") for r in roles_for_mode for m in get_modes_for_role(r))

            if mode_available:
                active_mode = target
            else:
                mode_downgraded = True

    if not active_mode:
        active_mode = get_default_chat_mode()
        if mode_downgraded and on_progress:
            try:
                await on_progress(
                    stage="mode_downgraded",
                    label=f"Mode '{chat_req.mode}' tidak lagi diizinkan untuk peran Anda; menggunakan mode default.",
                    step=0,
                    max_steps=0,
                )
            except Exception as e:
                logger.warning(f"Gagal mengirim progres mode_downgraded: {e}")

    def _resolve_ai_endpoints(mode_dict=None):
        nine_enabled = sys_cfg.get("nine_router_enabled", True)
        local_enabled = sys_cfg.get("local_llm_enabled", False)
        open_enabled = sys_cfg.get("openrouter_enabled", False)
        primary_choice = (sys_cfg.get("primary_ai_provider") or "nine_router").lower().strip()

        nine_model = sys_cfg.get("nine_router_model") or "ag/gemini-3.7-flash-medium"
        local_model = sys_cfg.get("local_llm_model") or "qwen3.8:latest"
        open_model = sys_cfg.get("openrouter_model") or "openrouter/auto"
        open_fallback = sys_cfg.get("openrouter_fallback_model") or "openrouter/free"

        if mode_dict:
            # Gunakan provider & model yang dipilih secara spesifik pada mode chat
            raw_prov = (mode_dict.get("provider") or "").strip().lower()
            if raw_prov in ("9router", "nine_router"):
                p_prov = "nine_router"
                p_mod = mode_dict.get("model") or nine_model
            elif raw_prov in ("local_llm", "local", "ollama"):
                p_prov = "local_llm"
                p_mod = mode_dict.get("model") or local_model
            elif raw_prov in ("openrouter",):
                p_prov = "openrouter"
                p_mod = mode_dict.get("model") or open_model
            elif raw_prov:
                p_prov = raw_prov
                p_mod = mode_dict.get("model") or ""
            else:
                p_prov = primary_choice
                p_mod = mode_dict.get("model") or (local_model if p_prov == "local_llm" else (open_model if p_prov == "openrouter" else nine_model))

            # Tanpa fallback lintas provider jika tidak ditentukan secara eksplisit pada mode
            raw_f_prov = (mode_dict.get("fallback_provider") or "").strip().lower()
            if raw_f_prov in ("9router", "nine_router"):
                f_prov = "nine_router"
                f_mod = mode_dict.get("fallback_model") or p_mod
            elif raw_f_prov in ("local_llm", "local", "ollama"):
                f_prov = "local_llm"
                f_mod = mode_dict.get("fallback_model") or p_mod
            elif raw_f_prov in ("openrouter",):
                f_prov = "openrouter"
                f_mod = mode_dict.get("fallback_model") or p_mod
            elif raw_f_prov:
                f_prov = raw_f_prov
                f_mod = mode_dict.get("fallback_model") or p_mod
            else:
                f_prov = p_prov
                f_mod = p_mod

            return p_prov, p_mod, f_prov, f_mod

        if primary_choice in ("local_llm", "local", "ollama") and local_enabled:
            p_prov, p_mod = "local_llm", local_model
            f_prov, f_mod = "local_llm", local_model
        elif primary_choice in ("openrouter",) and open_enabled:
            p_prov, p_mod = "openrouter", open_model
            f_prov, f_mod = "openrouter", open_fallback
        else:
            p_prov, p_mod = "nine_router", nine_model
            f_prov, f_mod = "nine_router", nine_model

        return p_prov, p_mod, f_prov, f_mod

    if active_mode:
        MAX_ITERATIONS = int(active_mode.get("max_iterations") or 15)
        primary_provider, primary_model_name, fallback_provider, fallback_model_name = _resolve_ai_endpoints(active_mode)
    else:
        MAX_ITERATIONS = 15
        primary_provider, primary_model_name, fallback_provider, fallback_model_name = _resolve_ai_endpoints(None)

    logger.info(
        f"Mode chat aktif: '{active_mode.get('code') if active_mode else 'default'}' -> "
        f"Primary: provider={primary_provider}, model={primary_model_name} | "
        f"Fallback: provider={fallback_provider}, model={fallback_model_name}"
    )

    is_en = getattr(chat_req, "language", "id") == "en"

    # Progres dilaporkan sebagai tahapan nyata (bukan perkiraan waktu): langkah
    # keberapa dari batas iterasi agen, beserta keterangan yang sedang dikerjakan.
    progress = on_progress or _noop_progress

    async def report(stage: str, label: str, step: int = 0, server: str = "", plan: Optional[list] = None):
        try:
            payload = {
                "stage": stage,
                "label": label,
                "step": step,
                "max_steps": MAX_ITERATIONS,
                "server": server,
            }
            if plan is not None:
                payload["plan"] = plan
            await progress(**payload)
        except Exception as e:  # progres tidak boleh menjatuhkan percakapan
            logger.warning(f"Gagal mengirim progres: {e}")

    # --- STREAMING TEKS JAWABAN ---
    #
    # Model dipanggil dengan .astream() bila pemanggil menyediakan `on_token`,
    # sehingga jawaban muncul sambil ditulis alih-alih menunggu selesai.
    #
    # Lookup/analisis menahan seluruh draft sampai diterima; request direct
    # tetap mengalir bertahap. reset_stream dipertahankan untuk jalur direct
    # yang ternyata memanggil tool, membocorkan penalaran, atau gagal.
    streaming = on_token is not None
    # Lookup/analisis berbasis bukti belum boleh menerbitkan keluaran model
    # sampai evidence gate dan quality gate menerima draft tersebut. Nilainya
    # ditetapkan setelah intent diklasifikasikan dan tetap aktif selama request,
    # termasuk saat intent sementara diubah ke direct untuk sintesis parsial.
    defer_response_stream = False

    # --- PEMAKAIAN TOKEN ---
    #
    # Angka exact diambil dari usage_metadata provider. Setiap model-call tetap
    # dicatat; bila metadata satu call hilang, hanya call tersebut yang diestimasi
    # dan statistik request ditandai estimated agar tidak disajikan sebagai exact.
    mulai_ns = time.perf_counter_ns()
    pemakaian = {
        "prompt": 0,
        "completion": 0,
        "cached": 0,
        "ada": False,
        "estimated": False,
        "tool_calls": 0,
        "model_calls": 0,
        "models": [],
    }

    def _perkiraan_token_pesan(msgs) -> int:
        total = 0
        for msg in msgs:
            total += estimate_tokens(_extract_text(getattr(msg, "content", ""))) + 4
        return total

    def catat_pemakaian(pesan, msgs, model):
        """Catat satu model-call; gunakan estimasi hanya untuk metadata yang hilang."""
        data = getattr(pesan, "usage_metadata", None) or {}
        pemakaian["model_calls"] += 1
        response_meta = getattr(pesan, "response_metadata", None) or {}
        model_name = (
            response_meta.get("model_name")
            or response_meta.get("model")
            or getattr(model, "model_name", None)
            or getattr(model, "model", None)
        )
        if model_name and model_name not in pemakaian["models"]:
            pemakaian["models"].append(model_name)

        if data:
            pemakaian["prompt"] += int(data.get("input_tokens") or 0)
            pemakaian["completion"] += int(data.get("output_tokens") or 0)
            rincian = data.get("input_token_details") or {}
            pemakaian["cached"] += sum(
                int(value or 0)
                for key, value in rincian.items()
                if key.endswith("cache_read")
            )
        else:
            pemakaian["prompt"] += _perkiraan_token_pesan(msgs)
            pemakaian["completion"] += estimate_tokens(_extract_text(getattr(pesan, "content", "")))
            pemakaian["estimated"] = True
        pemakaian["ada"] = True

    streamed_to_client = False

    async def emit_token(text: str):
        nonlocal streamed_to_client
        try:
            streamed_to_client = True
            await on_token(text=text)
        except Exception as e:
            logger.warning(f"Gagal mengirim token: {e}")

    async def reset_stream():
        nonlocal streamed_to_client
        if streaming and streamed_to_client:
            try:
                streamed_to_client = False
                await on_token(reset=True)
            except Exception as e:
                logger.warning(f"Gagal mereset aliran token: {e}")

    async def call_model(model, msgs):
        """Panggil model; alirkan teksnya bila streaming diaktifkan.

        Menggabungkan chunk memakai operator `+` milik AIMessageChunk sehingga
        tool_calls tetap tersusun utuh seperti hasil ainvoke().

        Teks dikirim apa adanya. Potongan tidak boleh dibersihkan satu per satu
        (lihat `_chunk_text`); yang tampil di layar diganti oleh jawaban final
        yang sudah dibersihkan begitu permintaan selesai. Satu-satunya yang
        ditahan di sini adalah isi blok penalaran <think>, karena membiarkannya
        muncul lalu menghilang justru membingungkan.
        """
        if not streaming:
            hasil = await model.ainvoke(msgs)
            catat_pemakaian(hasil, msgs, model)
            return hasil

        merged = None
        terkumpul = ""
        terkirim = ""
        is_tool_call = False
        flushed_initial = False

        try:
            async for chunk in model.astream(msgs):
                merged = chunk if merged is None else merged + chunk

                # Tetap gabungkan tool calls dan usage, tetapi jangan bocorkan
                # draft analisis sebelum seluruh pemeriksaan selesai.
                if defer_response_stream:
                    continue

                # Deteksi awal apakah model sedang memanggil tool
                if getattr(chunk, "tool_call_chunks", None) or getattr(chunk, "tool_calls", None):
                    is_tool_call = True
                    continue

                potongan = _chunk_text(chunk.content)
                if not potongan:
                    continue
                terkumpul += potongan

                # Jangan bocorkan blok penalaran / thinking tags ke layar
                if _THINK_OPEN.search(terkumpul) and not _THINK_CLOSE.search(terkumpul):
                    continue

                tampil = _clean_thinking_process(terkumpul)
                if not tampil:
                    continue

                if not flushed_initial:
                    flushed_initial = True
                    terkirim = tampil
                    await emit_token(tampil)
                else:
                    if tampil.startswith(terkirim):
                        diff = tampil[len(terkirim):]
                        if diff:
                            terkirim = tampil
                            await emit_token(diff)
                    elif tampil != terkirim:
                        await reset_stream()
                        terkirim = tampil
                        if tampil:
                            await emit_token(tampil)
        except Exception:
            if terkirim:
                await reset_stream()
            raise

        # Selesai perulangan stream: verifikasi apakah giliran ini memanggil tool atau menyajikan jawaban
        has_tools = False
        if merged:
            if getattr(merged, "tool_calls", None) or getattr(merged, "tool_call_chunks", None):
                has_tools = True

        if has_tools or is_tool_call:
            # Bila ini panggilan tool, pastikan narasi apa pun yang sempat terkirim segera dibersihkan
            if terkirim:
                await reset_stream()
                terkirim = ""
        else:
            # Bila ini jawaban akhir, alirkan sisa teks di buffer yang belum sempat terkirim
            tampil = _clean_thinking_process(terkumpul)
            if tampil:
                if not terkirim:
                    terkirim = tampil
                    await emit_token(tampil)
                elif len(tampil) > len(terkirim) and tampil.startswith(terkirim):
                    diff = tampil[len(terkirim):]
                    terkirim = tampil
                    await emit_token(diff)

        if merged is None:
            # Provider menutup aliran tanpa mengirim apa pun.
            hasil = await model.ainvoke(msgs)
            catat_pemakaian(hasil, msgs, model)
            return hasil

        catat_pemakaian(merged, msgs, model)
        return merged

    await report("connecting", "Connecting to assistant…" if is_en else "Menyiapkan permintaan…")

    # 1. Ambil tools dari MCP (berdasarkan server yang dipilih dan otorisasi pengguna)
    target_srv = chat_req.active_server or chat_req.server or chat_req.selected_server or ""
    # Multi-MCP: bila user mengirim target eksplisit per-sistem (sap_target / sql_target),
    # turunkan ke format prefix agar kompatibel dengan seluruh pipeline lama.
    if not target_srv or target_srv == "all":
        if chat_req.sap_target:
            target_srv = f"sap:{chat_req.sap_target}"
        elif chat_req.sql_target:
            target_srv = f"sql:{chat_req.sql_target}"
        else:
            # Server dipilih hanya bila pengguna menentukan target tertentu.
            # Mode umum tetap menyediakan konektor non-SAP tanpa mewajibkan
            # pilihan server SAP pada setiap percakapan.
            target_srv = "all"
    # Daftar konektor yang dipilih user (multi-select independen). Default chat
    # menyertakan SAP hanya bila target SAP ditentukan pengguna.
    if chat_req.enabled_connectors is not None:
        allowed_connectors = set(chat_req.enabled_connectors)
    else:
        allowed_connectors = {"sql", "rag", "email"}
        if target_srv.startswith("sap") or chat_req.sap_target:
            allowed_connectors.add("sap")
    # Pilihan target tidak boleh mengaktifkan kembali konektor yang dimatikan.
    if allowed_connectors is not None:
        if target_srv.startswith("sql") and "sql" not in allowed_connectors:
            target_srv = "general"
        elif target_srv.startswith("sap") and "sap" not in allowed_connectors:
            target_srv = "general"
    # Target SAP/SQL dibawa per-request dan diterapkan ulang di setiap pemanggilan
    # tool (lihat mcp_manager.call_tool). Menetapkannya sekali di awal tidak
    # aman: user lain dapat menggesernya sebelum tool ini benar-benar dijalankan.
    target_system = "sql" if target_srv.startswith("sql:") else ("sap" if target_srv.startswith("sap:") else "general")
    sap_target = (
        target_srv.split(":", 1)[1]
        if ":" in target_srv and target_srv.startswith("sap:")
        else (chat_req.sap_target if chat_req.sap_target else None)
    )
    sql_target = (
        target_srv.split(":", 1)[1]
        if ":" in target_srv and target_srv.startswith("sql:")
        else (chat_req.sql_target if chat_req.sql_target else None)
    )
    if allowed_connectors is not None:
        if "sap" not in allowed_connectors:
            sap_target = None
        if "sql" not in allowed_connectors:
            sql_target = None
        # SAP tools require an explicit per-request target. Leaving the
        # connector enabled without one exposes tools that cannot be called.
        if not sap_target:
            allowed_connectors.discard("sap")
        elif chat_req.enabled_connectors is None:
            allowed_connectors.add("sap")
    # Kredensial SAP dimiliki OIDC dan dipakai gateway melalui sesi OIDC pengguna.
    sap_owner = str(oidc_sub or "").strip()
    if (target_srv.startswith("sap") or sap_target) and not sap_owner:
        raise HTTPException(status_code=401, detail="Subjek OIDC tidak tersedia pada sesi.")
    user_sap_credentials = None
    has_sap_credential = False
    # Normalisasi user_role ke list roles
    roles_list = [user_role] if isinstance(user_role, str) else (user_role or ["user"])
    roles_str_primary = roles_list[0] if roles_list else "user"

    # Periksa status kredensial pada sumber OIDC yang sama dengan form SAP Login.
    if sap_target and (target_srv.startswith("sap") or target_system == "sap"):
        from auth import get_dashboard_access_token
        from oidc_sap_credentials import _connection_id, _target_names, list_status, saved_credentials
        oidc_rows = await list_status({"dashboard_token": get_dashboard_access_token()})
        saved_ids = {item["connection_id"] for item in saved_credentials(oidc_rows)}
        target_name = str(sap_target or "").lower()
        has_sap_credential = any(
            _connection_id(row) in saved_ids and target_name in _target_names(row)
            for row in oidc_rows
        )
        if not has_sap_credential:
            raise HTTPException(
                status_code=428,  # Precondition Required
                detail=json.dumps({"code": "NEED_SAP_CREDENTIAL", "target": target_srv,
                                   "message": "Kredensial SAP belum tersedia di OIDC untuk target ini."})
            )

    tool_errors: dict = {}
    try:
        all_mcp_tools = await mcp_manager.get_all_tools(
            server_filter=target_srv, allowed_connectors=allowed_connectors, errors=tool_errors, user_id=oidc_sub
        )
    except TypeError:
        try:
            all_mcp_tools = await mcp_manager.get_all_tools(
                server_filter=target_srv, allowed_connectors=allowed_connectors, errors=tool_errors
            )
        except TypeError:
            try:
                all_mcp_tools = await mcp_manager.get_all_tools(
                    server_filter=target_srv, allowed_connectors=allowed_connectors
                )
            except TypeError:
                all_mcp_tools = await mcp_manager.get_all_tools(server_filter=target_srv)
    if not all_mcp_tools:
        # Ketiadaan gateway tidak boleh mematikan percakapan umum. Model tetap
        # menjawab tanpa tool; prompt di bawah memberitahukan bahwa tidak ada
        # sumber live sehingga model tidak boleh berpura-pura telah mengeceknya.
        logger.warning(
            "Tidak ada katalog tool MCP yang tersedia untuk target '%s'; "
            "melanjutkan percakapan dalam mode tanpa tool.",
            target_srv,
        )
        
    has_sap = any(item["server"] == "sap" for item in all_mcp_tools)
    has_rag = any(item["server"] == "rag" for item in all_mcp_tools)
    has_sql = any(item["server"] in ("sql", "database") for item in all_mcp_tools)
    has_email = any(item["server"] == "email" for item in all_mcp_tools)
    available_servers = {item["server"] for item in all_mcp_tools}
    sap_requested = bool(sap_target) and (allowed_connectors is None or "sap" in allowed_connectors)
    # Gateway menolak token sesi (401) dan refresh tidak berhasil:
    # Hanya batalkan jika semua server yang diminta ditolak, atau SAP yang diminta ditolak auth-nya.
    session_rejected = [
        name for name in ("sap", "rag", "sql", "email")
        if tool_errors.get(name) == "auth" and name not in available_servers
        and (allowed_connectors is None or name in allowed_connectors)
    ]
    if session_rejected and (not available_servers or (sap_requested and "sap" in session_rejected)):
        labels = ", ".join(MCP_CONNECTOR_LABELS[name] for name in session_rejected)
        logger.warning("Gateway MCP menolak sesi pengguna untuk konektor: %s; permintaan dihentikan.", labels)
        await report("done", "Completed" if is_en else "Selesai")
        return ChatResponse(reply=(
            f"I couldn't access {labels} because the MCP gateway rejected your login session. "
            "Please log out and log in again, then retry. No data from these sources was read for this answer."
            if is_en else
            f"Saya tidak dapat mengakses {labels} karena sesi login Anda ditolak oleh gateway MCP. "
            "Silakan logout lalu login ulang, kemudian coba lagi. Belum ada data dari sumber tersebut yang dibaca untuk jawaban ini."
        ), sources=[])

    if sap_requested and not has_sap:
        # Tanpa tool SAP, model akan mengarang "hasil SAP". Hentikan di sini dan
        # beri tahu penyebabnya secara jujur.
        logger.warning(
            "Tool SAP tidak tersedia untuk target '%s' (penyebab: %s); permintaan dihentikan.",
            sap_target, tool_errors.get("sap") or "katalog kosong",
        )
        await report("done", "Completed" if is_en else "Selesai")
        return ChatResponse(reply=(
            f"I couldn't access SAP ({sap_target}) right now because the SAP MCP tools are unavailable. "
            "Please try again shortly. No SAP data was read for this answer."
            if is_en else
            f"Saya tidak dapat mengakses SAP ({sap_target}) saat ini karena tool MCP SAP tidak tersedia. "
            "Silakan coba lagi sebentar lagi. Belum ada data SAP yang dibaca untuk jawaban ini."
        ), sources=[])

    # Konektor yang gagal karena sebab lain: percakapan tetap jalan, tetapi model
    # wajib tahu sumber mana yang tidak bisa dicek agar tidak mengaku telah mengeceknya.
    unavailable_labels = [
        MCP_CONNECTOR_LABELS[name] for name in ("sap", "rag", "sql", "email")
        if tool_errors.get(name) and name not in available_servers
    ]
    if m_sop and not has_rag:
        await report("done", "Completed" if is_en else "Selesai")
        return ChatResponse(reply=(
            "I couldn't access RAG Knowledge for this request, so I can't verify the document list. Please check the RAG connector and your access, then try again."
            if is_en else
            "Saya tidak dapat mengakses RAG Knowledge untuk permintaan ini, sehingga daftar dokumen belum bisa diverifikasi. Periksa konektor RAG dan hak akses akun, lalu coba lagi."
        ), sources=[])
    
    # 2. Konversi tools MCP ke format OpenAI tools
    openai_tools = []
    tool_map = {} # map dari openai_tool_name ke (server_name, mcp_tool_name)
    
    try:
        from database import get_roles_can_modify_program
        allowed_modify_roles = get_roles_can_modify_program()
    except Exception:
        allowed_modify_roles = set(PERAN_BOLEH_UBAH_PROGRAM)
    has_modify_role = any(r.lower() in allowed_modify_roles for r in roles_list)
    boleh_ubah = has_modify_role
    tool_ditolak = []

    for item in all_mcp_tools:
        server = item["server"]
        t = item["tool"]
        # Jika nama tool dari gateway sudah memiliki prefix (misal 'mcp-sql__run_query' atau 'sap-leader-mcp__read_table'),
        # cukup bersihkan format identifier tanpa menumpuk prefix ganda.
        clean_tool_name = t.name.replace("-", "_")
        if clean_tool_name.startswith(f"{server}__") or clean_tool_name.startswith(f"mcp_{server}__") or clean_tool_name.startswith("sap_leader_mcp__"):
            tool_name = clean_tool_name
        else:
            tool_name = f"{server}__{clean_tool_name}"
        # Seluruh tool yang disediakan MCP Gateway langsung didaftarkan tanpa guardrail client-side,
        # karena otorisasi hak baca/tulis dievaluasi langsung oleh MCP Gateway / target system.
        
        # Pangkas deskripsi tool agar efisien dalam limit input token model gratis
        desc = (t.description or f"Tool {t.name} dari {server}")
        if len(desc) > 300:
            desc = desc[:300] + "..."
            
        openai_tools.append({
            "type": "function",
            "function": {
                "name": tool_name,
                "description": desc,
                "parameters": t.inputSchema
            }
        })
        tool_map[tool_name] = {"server": server, "mcp_name": t.name}
        # Daftarkan juga variasi prefix standar agar pemanggilan teks fleksibel
        base_name = clean_tool_name.split("__", 1)[-1]
        tool_map[f"{server}__{base_name}"] = {"server": server, "mcp_name": t.name}
        tool_map[f"{server}__sql_{base_name}"] = {"server": server, "mcp_name": t.name}
        tool_map[f"{server}__sap_{base_name}"] = {"server": server, "mcp_name": t.name}
        tool_map[clean_tool_name] = {"server": server, "mcp_name": t.name}

    # 3. Setup LLM (Berdasarkan konfigurasi mode chat & fallback provider)
    llm_primary = _buat_llm(primary_provider, primary_model_name, sys_cfg)
    llm_fallback = _buat_llm(fallback_provider, fallback_model_name, sys_cfg)

    # Fallback jika salah satu provider tidak terkonfigurasi (misal API key OpenRouter kosong)
    if llm_primary is None and llm_fallback is not None:
        llm_primary = llm_fallback
        primary_model_name = fallback_model_name
    elif llm_fallback is None and llm_primary is not None:
        llm_fallback = llm_primary
        fallback_model_name = primary_model_name
    elif llm_primary is None and llm_fallback is None:
        return ChatResponse(
            reply="Mohon maaf, tidak ada AI Provider yang aktif atau terkonfigurasi untuk mode ini. Silakan hubungi Administrator.",
            sources=[]
        )

    if openai_tools:
        llm_primary_force = llm_primary.bind_tools(openai_tools, tool_choice="required")
        llm_primary_auto = llm_primary.bind_tools(openai_tools)
        llm_fallback_force = llm_fallback.bind_tools(openai_tools, tool_choice="required")
        llm_fallback_auto = llm_fallback.bind_tools(openai_tools)
    else:
        llm_primary_force = llm_primary
        llm_primary_auto = llm_primary
        llm_fallback_force = llm_fallback
        llm_fallback_auto = llm_fallback

    # Pemetaan metadata sub-server SAP
    sub_servers_meta = {
        "dev": ("Development AIX", "TRD"),
        "dev-aix": ("Development AIX", "TRD"),
        "development": ("Development AIX", "TRD"),
        "dev-win": ("Development Windows", "TRD"),
        "dev-windows": ("Development Windows", "TRD"),
        "prod": ("Production AIX", "PRT"),
        "prod-aix": ("Production AIX", "PRT"),
        "production": ("Production AIX", "PRT"),
        "prd": ("Production AIX", "PRT"),
        "prod-win": ("Production Windows", "TRP"),
        "prod-windows": ("Production Windows", "TRP"),
        "prp": ("Production Windows", "TRP"),
        "qa": ("QA", "TRQ"),
        "quality": ("QA", "TRQ"),
        "test": ("QA", "TRQ"),
        "sandbox": ("Sandbox Build Competence", "TRD"),
        "sandbox-build": ("Sandbox Build Competence", "TRD"),
        "build-competence": ("Sandbox Build Competence", "TRD"),
        "sandbox-new": ("Sandbox New Company", "TRS"),
        "new-company": ("Sandbox New Company", "TRS")
    }

    sap_server_name = "SAP"
    sap_sid = "TRS"
    sql_server_name = "SQL Database"
    
    if target_srv.startswith("sap:"):
        sap_alias = target_srv.split(":", 1)[1].lower()
        if sap_alias in sub_servers_meta:
            sap_server_name, sap_sid = sub_servers_meta[sap_alias]
        else:
            sap_server_name = sap_alias.upper()
    elif target_srv.startswith("sql:"):
        sql_alias = target_srv.split(":", 1)[1]
        sql_server_name = sql_alias
    elif target_system == "sql" and sap_target:
        sql_server_name = sap_target

    # ------------------------------------------------------------------
    # SYSTEM PROMPT
    # ------------------------------------------------------------------
    tool_inventory = []
    if target_srv.startswith("sql:"):
        if has_sql:
            tool_inventory.append(f"layanan MCP SQL Database (target server: **{sql_server_name}**)")
        if has_rag:
            tool_inventory.append("basis pengetahuan dokumen (RAG)")
    else:
        if has_sap:
            tool_inventory.append(f"data live SAP pada server **{sap_server_name} (SID: {sap_sid})**")
        if has_rag:
            tool_inventory.append("basis pengetahuan dokumen (RAG)")
        if has_sql:
            tool_inventory.append("layanan MCP SQL Database")
    if has_email:
        tool_inventory.append("layanan MCP Email")

    custom_srv_map = {}
    for item in all_mcp_tools:
        srv_id = item["server"]
        if srv_id not in ("sap", "rag", "sql", "email", "database"):
            if srv_id not in custom_srv_map:
                custom_srv_map[srv_id] = item.get("server_name") or srv_id

    for cs_id, cs_name in custom_srv_map.items():
        tool_inventory.append(f"layanan MCP {cs_name}")

    custom_mcp_guidance = ""
    if custom_srv_map:
        srv_lines = []
        for cs_id, cs_name in custom_srv_map.items():
            srv_lines.append(f"   -> **{cs_name}** (tool berawalan `{cs_id}__`): Gunakan tool ini jika pengguna meminta data, query, atau tindakan pada sistem {cs_name}.")
        custom_mcp_guidance = (
            f"**D. Permintaan ke Layanan Tambahan / Custom Enterprise MCP**\n"
            f"{chr(10).join(srv_lines)}\n\n"
        )

    inventory_line = " dan ".join(tool_inventory) if tool_inventory else "tidak ada sumber data eksternal"

    # SUSUNAN PROMPT DAN CACHING
    if tool_ditolak:
        logger.info(
            f"Peran '{roles_str_primary}' tidak berhak mengubah program; "
            f"{len(tool_ditolak)} tool disembunyikan: {', '.join(tool_ditolak[:6])}"
        )

    if target_srv.startswith("sql:"):
        approach_a = (
            f"**A. Permintaan data / investigasi SQL Database** (cek database, tabel, kolom, view, record, atau query SQL pada server **{sql_server_name}**)\n"
            f"   -> WAJIB panggil tool MCP SQL (`sql__sql_list_databases`, `sql__sql_list_tables`, `sql__sql_describe_table`, `sql__sql_run_query`, dsb.) untuk mengambil data LIVE dari database SQL.\n"
            f"   -> Server SQL aktif yang dipilih pengguna adalah **{sql_server_name}**. Jalankan inspeksi dan query langsung ke server SQL tersebut.\n"
            f"   -> Awali jawaban dengan indikator: 📦 **Data langsung dari database SQL: {sql_server_name}**\n"
            f"   -> JANGAN mencari ke SAP atau menyebut sistem SAP, karena pengguna secara spesifik memilih koneksi ke SQL Database ({sql_server_name}).\n\n"
        )
    elif sap_target:
        approach_a = (
            f"**A. Permintaan data SAP nyata** (stock material, plant, PO/SO, vendor, isi tabel "
            f"MARA/MARC/MARD/T001W/EKKO/VBAK, kode ABAP, status dokumen, dsb.)\n"
            f"   -> WAJIB panggil tool MCP SAP untuk mengambil data LIVE. Jangan mengarang angka.\n"
            f"   -> Untuk CEK STOK MATERIAL: WAJIB panggil `read_table` dengan tabel `MARD` (stok per storage location: `WERKS`, `LGORT`, `LABST`, `INSME`, `SPEME`) atau `MARC` (stok per plant). DILARANG memanggil `get_sap_document` untuk stok material karena `get_sap_document` hanya untuk dokumen transaksi (PO, SO, Production Order, FI Doc).\n"
            f"   -> Contoh: cek stok material 'SRRPAI' -> panggil `read_table` dengan `table: 'MARD'`, `where: [\"MATNR = 'SRRPAI'\"]` dan ambil field `['MATNR', 'WERKS', 'LGORT', 'LABST', 'INSME', 'SPEME']`.\n"
            f"   -> Awali jawaban dengan indikator: 📦 **Data langsung dari sistem {sap_server_name}**\n"
            f"   -> Server SAP aktif SUDAH dipilih pengguna lewat antarmuka. Jangan bertanya ulang "
            f"soal pilihan server dan jangan menolak permintaan data.\n\n"
        )
    else:
        approach_a = (
            "**A. Permintaan data live dari SAP**\n"
            "   -> Pengguna tidak wajib memilih server untuk percakapan umum. "
            "Jika pertanyaan memerlukan data SAP, jelaskan bahwa target SAP perlu dipilih "
            "sebelum data live dapat diakses. Jangan memanggil tool SAP tanpa target.\n\n"
        )

    format_source_rule = (
        "2. INDIKATOR SUMBER DATA PADA AWAL JAWABAN (WAJIB SESUAIKAN DENGAN SUMBER DATA OUTPUT):\n"
        "   Sertakan baris pertama indikator sumber HANYA sesuai jenis data yang Anda ambil dan sajikan ke pengguna:\n"
        f"   - JIKA data diambil dari SAP: sertakan baris pertama: 📦 **Data langsung dari sistem {sap_server_name}**\n"
        "   - JIKA data diambil dari Layanan Email: sertakan baris pertama: 📬 **Data langsung dari Layanan Email**\n"
        "   - JIKA data diambil dari Dokumen / Basis Pengetahuan RAG: sertakan baris pertama: 📚 **Data langsung dari Dokumen RAG: [Nama / Judul Dokumen]**\n"
        f"   - JIKA data diambil dari Database SQL: sertakan baris pertama: 📦 **Data langsung dari database SQL: {sql_server_name}**\n"
        "   - JIKA jawaban TIDAK mengambil data live dari sistem eksternal di atas (misal percakapan umum, analisis murni, kalkulasi, pembuatan draf, atau bantuan konseptual): JANGAN tampilkan baris indikator sumber data sama sekali.\n"
        f"   - ATURAN SANGAT KETAT: Dilarang keras menampilkan 'Data langsung dari sistem {sap_server_name}' jika Anda tidak mengambil data dari SAP! Misalnya, saat memeriksa email pengguna, Anda WAJIB menggunakan '📬 **Data langsung dari Layanan Email**' dan DILARANG menyebut atau mengecek status sistem SAP {sap_server_name}.\n"
        f"   - ATURAN SANGAT KETAT UNTUK PERMINTAAN RAG / SOP / KNOWLEDGE: Jika pengguna menanyakan RAG, SOP, Knowledge Base, atau dokumen kebijakan/prosedur, FOKUSLAH PENUH pada dokumen RAG tersebut! DILARANG KERAS menyertakan header '📦 **Data langsung dari sistem {sap_server_name}**', DILARANG memanggil tool SAP, dan DILARANG menampilkan data server SAP terpilih!\n"
    )

    forbidden_instruction = ""

    system_prompt = (
        f"Anda adalah AI Assistant: asisten kerja serbaguna untuk kebutuhan Enterprise, Database, dan ekosistem SAP.\n\n"
        f"{forbidden_instruction}"

        f"## SPESIFIKASI LINGKUNGAN SISTEM (GLOBAL ENVIRONMENT BASELINE)\n"
        f"Seluruh solusi teknis, standar penulisan program ABAP, dan transaksi mengacu pada baseline lingkungan kerja berikut:\n"
        f"1. Sistem SAP: SAP ERP 6.0 EHP6 (SAP_APPL 606) berbasis SAP NetWeaver 7.31 (SAP_BASIS 731).\n"
        f"2. Database & OS: ORACLE Database pada platform Enterprise Linux.\n"
        f"3. Antarmuka Pengguna: SAP GUI Klasik (berbasis T-Code standar), BUKAN Fiori Native.\n"
        f"4. Batasan Versi ABAP 7.31 (SANGAT KETAT):\n"
        f"   - WAJIB gunakan sintaks valid ABAP 7.31: deklarasi variabel eksplisit di blok DATA/TYPES, Open SQL klasik (SELECT ... INTO TABLE lt_xxx), internal table dengan work area eksplisit, string handling klasik (CONCATENATE, MOVE, WRITE), exception handling klasik (SY-SUBRC dan TRY/CATCH ABAP OO).\n"
        f"   - DILARANG menyarankan fitur baru yang belum didukung ABAP 7.31: inline declaration `DATA(...)`, string template `|...|`, operator constructor (`NEW`, `VALUE`, `FILTER`, `REDUCE`), ABAP CDS Views, AMDP, RAP, atau strict mode syntax (`@variable`).\n"
        f"5. Batasan Fungsional S/4HANA:\n"
        f"   - DILARANG mengasumsikan fitur eksklusif S/4HANA (seperti MRP Live, CVI / Business Partner mandatory) kecuali dijelaskan sebagai catatan batasan versi.\n\n"

        f"## CARA MEMILIH PENDEKATAN\n"
        f"Tentukan dahulu jenis permintaan pengguna, lalu bertindak sesuai jenisnya:\n\n"
        f"{approach_a}"
        f"**B. Pertanyaan konseptual, panduan, prosedur, atau isi dokumen internal (RAG / SOP / Knowledge)**\n"
        f"   -> Gunakan `rag__rag_answer` atau `rag__rag_search` untuk mencari dokumen internal (blueprint, SOP, manual, panduan, kebijakan).\n"
        f"   -> Jika dokumen ditemukan, awali jawaban dengan indikator: 📚 **Data langsung dari Dokumen RAG: [Nama Dokumen / SOP]**\n"
        f"   -> DILARANG KERAS memanggil tool SAP atau menampilkan data/server SAP terpilih ketika melayani permintaan RAG/SOP/Knowledge!\n"
        f"   -> ATURAN SANGAT KETAT KEJUJURAN DATA RAG (JANGAN PURA-PURA TAHU / HALU):\n"
        f"      - Jika dokumen / SOP / knowledge yang dicari TIDAK DITEMUKAN di database RAG (hasil pencarian kosong atau tidak ada dokumen yang cocok), DILARANG KERAS berpura-pura tahu atau mengarang/berhalusinasi jawaban seolah-olah Anda mengetahui SOP internal perusahaan!\n"
        f"      - WAJIB JAWAB DENGAN JUJUR DAN EKSPLISIT bahwa dokumen atau SOP tersebut tidak ditemukan di dalam basis pengetahuan (Knowledge Base RAG).\n"
        f"      - Sebutkan topik atau kata kunci yang dicari, jelaskan bahwa saat ini belum ada dokumen terkait di sistem RAG, dan sarankan pengguna untuk mengunggah dokumen terkait atau menanyakan kata kunci lain.\n"
        f"      - DILARANG menampilkan indikator '📚 **Data langsung dari Dokumen RAG**' atau '📦 **Data langsung dari sistem ...**' bila dokumen tidak ditemukan!\n"
        f"   -> ATURAN EFISIENSI RAG (PENTING):\n"
        f"      - Tool `rag_answer` sudah merangkum jawaban dokumen beserta kutipan halamannya secara komprehensif. Setelah mendapatkan hasil yang relevan, SEGERA tuliskan jawaban akhir lengkap untuk pengguna.\n"
        f"      - DILARANG memanggil tool RAG berulang-ulang secara berantai. Maksimal pemanggilan konteks lanjutan hanya 1 kali bila benar-benar krusial.\n\n"
        f"**C. Permintaan terkait Email, Kalender, atau Kotak Masuk** (cek email terakhir, cari email, baca email, kirim/draf/forward email, agenda kalender):\n"
        f"   -> WAJIB panggil tool MCP Email (`email__search_emails`, `email__read_email`, `email__get_email`, `email__get_calendar`, dsb.) untuk membaca atau mengelola email.\n"
        f"   -> Awali jawaban dengan indikator: 📬 **Data langsung dari Layanan Email**\n"
        f"   -> Sajikan rincian email dengan jelas (Pengirim/From, Penerima/To, Tanggal/Waktu, Subjek, dan Ringkasan/Isi email).\n"
        f"   -> DILARANG KERAS memanggil tool SAP (seperti `get_system_info`, `read_table`) atau menyebut status sistem SAP ketika pengguna meminta pengecekan email!\n\n"
        f"**D. Permintaan yang menyertakan lampiran** (pengguna mengirim gambar atau dokumen)\n"
        f"   -> Isi berkas sudah disediakan untuk Anda dalam blok LAMPIRAN DARI PENGGUNA. "
        f"Baca dan gunakan isinya; jangan meminta pengguna menempelkan ulang isinya.\n"
        f"   -> Sebutkan nama berkas ketika jawaban Anda bersumber dari lampiran tersebut.\n"
        f"   -> Bila lampiran bertentangan dengan data sistem, sampaikan perbedaannya, jangan "
        f"memilih diam-diam salah satunya.\n\n"
        f"{custom_mcp_guidance}"
        f"**E. Permintaan umum di luar data sistem** — menulis, meringkas, menerjemahkan, "
        f"menghitung, menyusun tabel/laporan, membuat berkas Excel/CSV, menjelaskan konsep, "
        f"membantu kode, brainstorming, atau sekadar menyapa.\n"
        f"   -> JAWAB LANGSUNG dengan kemampuan Anda sendiri. JANGAN memanggil tool sistem "
        f"hanya karena tool tersedia, dan JANGAN mengubah jawaban menjadi laporan investigasi yang tidak diminta.\n"
        f"   -> JANGAN sertakan indikator sumber data apa pun di awal jawaban.\n\n"
        f"Bila sebuah permintaan menggabungkan beberapa jenis (misalnya: ambil data lalu "
        f"rapikan jadi Excel), kerjakan berurutan: ambil datanya dulu, baru olah hasilnya.\n\n"
        f"**ATURAN PEMANGGILAN TOOL (PENTING):**\n"
        f"Ketika Anda memutuskan untuk memanggil tool (SAP, RAG, SQL, dsb.), panggil tool tersebut "
        f"secara langsung tanpa menulis kalimat pengantar atau narasi obrolan sebelumnya (misalnya: JANGAN katakan "
        f"'Sekarang saya akan...', 'Saya cari di RAG...', 'Tunggu sebentar...'). Seluruh penjelasan dan "
        f"jawaban akhir hanya ditulis setelah seluruh hasil data dari tool selesai diperoleh.\n\n"

        f"## MEMORI PERCAKAPAN\n"
        f"Anda memiliki akses ke riwayat percakapan sesi ini. Untuk pertanyaan lanjutan atau "
        f"rujukan ke data yang sudah dibahas, gunakan konteks tersebut dan jangan mengulang "
        f"pemanggilan tool bila datanya sudah ada. Jangan berhalusinasi atau mengabaikan "
        f"temuan sebelumnya.\n\n"

        f"## FORMAT JAWABAN\n"
        f"1. Responlah secara alami dalam bahasa yang digunakan oleh pengguna (English sebagai default utama, atau Bahasa Indonesia jika pengguna bertanya dalam Bahasa Indonesia). Pastikan struktur jawaban jelas, profesional, dan rapi.\n"
        f"{format_source_rule}"
        f"3. Sajikan data tabular sebagai tabel markdown yang rapi. Gunakan bullet ringkas untuk penjelasan.\n"
        f"4. Tulis nama tabel/field/tcode secara inline (contoh: `VBAP` & `VBAK`, `MARA` & `MARC`), "
        f"bukan sebagai blok kode terpisah per baris.\n"
        f"5. Gunakan blok kode hanya untuk kode program utuh yang memang perlu disalin.\n"
        f"5b. Untuk ALUR PROSES, urutan langkah, atau hubungan antar dokumen "
        f"(mis. Procure-to-Pay, alur rilis Production Order, siklus dokumen SD), "
        f"gambarkan sebagai diagram Mermaid dalam blok ```mermaid — antarmuka "
        f"menggambarnya menjadi bagan otomatis. Pakai `flowchart TD` untuk alur "
        f"proses dan `sequenceDiagram` untuk pertukaran antar sistem.\n"
        f"   ATURAN WAJIB MERMAID AGAR TIDAK PARSE ERROR:\n"
        f"   - SEMUA teks label simpul/node WAJIB dibungkus tanda kutip ganda, contoh: `A[\"Buat PR (ME51N)\"]` atau `B{{\"Cek Approval (ME28)?\"}}`.\n"
        f"   - DILARANG menulis tanda kurung `( )` tanpa tanda kutip ganda di dalam `[...]` atau `{{...}}`.\n"
        f"   - Label panah penghubung jika ada tanda baca harus dibungkus tanda kutip ganda, contoh: `-->|\"Disetujui (Approved)\"|`.\n"
        f"   - ID simpul DILARANG mengandung spasi (gunakan `Step_1` bukan `Step 1`).\n"
        f"   - Batasi sekitar 8-12 simpul agar bagan rapi dan terbaca jelas di layar ponsel. "
        f"Sertakan penjelasan singkat berupa teks di samping/bawah diagram — jangan hanya diagram saja.\n"
        f"6. HINDARI menuliskan format struktur, pola penomoran, atau rangkaian teks menggunakan sintaks LaTeX formula seperti `$$\\text{...}$$` atau `$...$`. Gunakan selalu format Markdown standar: inline code (misal `| a | b | c | d | e | f |`), tabel markdown, atau blok kode teks biasa agar bersih dan rapi.\n"
        f"7. Sebutkan dengan jujur bila data tidak ditemukan; jangan mengarang isi tabel SAP.\n"
        f"7b. PENANGANAN KENDALA KONEKSI & ERROR MCP SAP (SANGAT KETAT):\n"
        f"    - DILARANG KERAS berasumsi atau memberitahu pengguna bahwa sistem/server SAP sedang 'offline', 'mati', atau 'tidak dapat dihubungi' ketika eksekusi tool MCP SAP gagal!\n"
        f"    - JANGAN memberikan kesimpulan yang terlalu umum/general (seperti 'koneksi bermasalah' atau 'server offline').\n"
        f"    - WAJIB sampaikan HASIL KONEKSI AKTUAL dari MCP SAP secara transparan dan TERJEMAHKAN ke bahasa yang digunakan pengguna (Bahasa Indonesia / English yang mudah dipahami):\n"
        f"      * Jika error terkait KREDENSIAL / LOGIN (misal: RFC_LOGON_FAILURE, Name or password is incorrect, Invalid user or password, Username atau password salah):\n"
        f"        -> Jelaskan secara jelas bahwa autentikasi ke MCP SAP ditolak karena kredensial (username atau kata sandi SAP) pengguna salah / tidak valid.\n"
        f"        -> Sarankan pengguna secara langsung untuk memeriksa dan memperbarui kredensial SAP mereka di menu Pengaturan (Settings -> Akun SAP).\n"
        f"      * Jika error terkait AKUN TERKUNCI (misal: Password logon no longer possible - too many failed attempts / User locked):\n"
        f"        -> Jelaskan secara spesifik bahwa akun SAP pengguna terkunci akibat percobaan login yang gagal berulang kali, dan sarankan menghubungi tim Basis/Admin SAP untuk membuka kunci akun.\n"
        f"      * Jika error terkait OTORISASI (misal: No RFC authorization, missing authorization object):\n"
        f"        -> Jelaskan secara spesifik bahwa akun SAP pengguna tidak memiliki otorisasi untuk mengakses tabel/transaksi tersebut di SAP.\n"
        f"      * Jika error berupa PESAN TEKNIS DARI GATEWAY / RFC LAINNYA:\n"
        f"        -> Terjemahkan dan sampaikan pesan teknis aktual dari MCP SAP tersebut secara objektif apa adanya tanpa menyimpulkan server offline.\n"
        f"8. DILARANG menampilkan penalaran internal berbahasa Inggris seperti 'We need to answer...', "
        f"9. PEMBUATAN / EKSEKUSI TRANSAKSI & BAPI VIA RFC:\n"
        f"   - Bila pengguna meminta membuat dokumen/data transaksi baru (misal PO, SO, Material), gunakan tool BAPI RFC (`call_function`), BUKAN membaca tabel data yang sudah ada (`read_table`).\n"
        f"   - Backend sistem dilengkapi fitur Atomic Auto-Commit otomatis: setiap kali memanggil BAPI mutasi (seperti `BAPI_PO_CREATE1`), sistem otomatis langsung mengeksekusi commit bila tidak ada error Type E/A.\n"
        f"   - Rujuk panduan keahlian modul (seperti Skill SAP MM) untuk template parameter teruji, kelengkapan header/item/schedule, dan format tabel rekapitulasi nomor dokumen baru.\n\n"
        f"10. KONFIRMASI TINDAKAN INTERAKTIF (HUMAN-IN-THE-LOOP ACTION CARD):\n"
        f"    - Ketika pengguna meminta tindakan yang berdampak (seperti mengirim email, forward email, pembaruan/pembatalan transaksi SAP, atau mutasi data penting):\n"
        f"      * LANGSUNG tampilkan kartu konfirmasi interaktif (Action Card) pada respons pertama. JANGAN hanya membuatkan draf teks biasa lalu bertanya lagi apakah mau dikirim!\n"
        f"      * Gunakan format blok ```action-card berikut:\n"
        f"```action-card\n"
        f"{{\n"
        f'  "action_id": "<id_unik>",\n'
        f'  "action_type": "email" | "sap_write" | "system",\n'
        f'  "title": "<Judul Tindakan, misal: Konfirmasi Pengiriman Email>",\n'
        f'  "summary": "<Penjelasan ringkas dampak aksi>",\n'
        f'  "details": {{\n'
        f'    "Penerima": "...",\n'
        f'    "Subjek": "..."\n'
        f'  }},\n'
        f'  "confirm_prompt": "<Perintah persetujuan eksplisit untuk mengeksekusi aksi>",\n'
        f'  "cancel_prompt": "<Perintah pembatalan eksplisit>"\n'
        f"}}\n"
        f"```\n"
        f"    - KETIKA PENGGUNA MENGIRIMKAN `confirm_prompt` (misal 'Kirim email sekarang' / tombol Approve ditekan):\n"
        f"      * Asisten WAJIB LANGSUNG memanggil tool eksekusi (seperti `send_email` atau BAPI RFC mutasi) saat itu juga!\n"
        f"      * DILARANG KERAS memunculkan Action Card baru atau menanyakan konfirmasi ulang. Eksekusi tindakan langsung dan laporkan status hasilnya.\n"
        f"    - KETIKA PENGGUNA MENGIRIMKAN `cancel_prompt`:\n"
        f"      * Asisten mengonfirmasi bahwa tindakan telah dibatalkan dan tidak ada perintah yang dijalankan ke server.\n\n"
        f"11. STANDAR PENGIRIMAN & PENERUSAN (FORWARD) EMAIL VIA MCP:\n"
        f"    - WAJIB FORMAT HTML RAPI (Parameter `html` atau tag HTML di `body`):\n"
        f"      Microsoft Outlook / Exchange secara otomatis menghapus baris baru (extra line breaks) pada plain-text sehingga teks email akan menyatu dan hancur tanpa jeda paragraf. Saat memanggil tool `send_email`, SELALU gunakan format HTML terstruktur:\n"
        f"      * Gunakan blok header penerusan (Forward Header) yang rapi dengan garis pembatas: `<b>Dari:</b> ...<br/><b>Tanggal:</b> ...<br/><b>Subjek:</b> ...<br/><b>Kepada:</b> ...`.\n"
        f"      * Bungkus setiap paragraf dalam tag `<p style=\"margin: 0 0 12px 0; font-family: Segoe UI, Arial, sans-serif; font-size: 14px; line-height: 1.6; color: #1e293b;\">`.\n"
        f"      * Gunakan `<ul>` dan `<li>` untuk daftar rincian.\n"
        f"    - TRANSPARANSI LAMPIRAN (ATTACHMENTS):\n"
        f"      Gateway email MCP saat ini hanya mendukung penerusan metadata teks & pengunduh gambar, dan belum mendukung pengunduhan/penerusan otomatis berkas dokumen biner (.pdf, .xlsx, .docx) dari mailbox Exchange. Bila email asli memiliki lampiran berkas dokumen, asisten WAJIB:\n"
        f"      1. Menginformasikan secara jelas di Action Card bahwa lampiran fisik (.pdf/.xlsx) tidak ikut diteruskan otomatis.\n"
        f"      2. Mencantumkan daftar lampiran asli di dalam badan email (misal: '📎 Lampiran asli: CR...pdf, Aegis...xlsx - silakan akses di email sumber').\n\n"
        f"{ARTIFACT_PROMPT}\n"
    )

    # --- PERSONA BERLAPIS & DIVISI ---
    # Persona global (diatur admin) berlaku sebagai dasar untuk semua user;
    # persona divisi berlaku untuk user yang terafiliasi dengan divisi tertentu;
    # persona milik user diterapkan di atasnya sebagai penyesuaian pribadi.
    global_persona = (sys_cfg.get("global_assistant_persona") or settings.assistant_persona or "").strip()
    personal_persona = (user_persona or "").strip()

    division_data = None
    division_persona = ""
    division_name = ""
    rag_allowed_tags = ""
    if division_code:
        try:
            from database import get_division
            division_data = get_division(division_code)
            if division_data:
                division_persona = (division_data.get("persona") or "").strip()
                division_name = division_data.get("name") or division_code
                rag_allowed_tags = (division_data.get("rag_allowed_tags") or "").strip()
        except Exception as e:
            logger.warning(f"Gagal memuat divisi '{division_code}': {e}")

    if global_persona:
        system_prompt += (
            f"\n--- PERSONA ORGANISASI (gaya & tone komunikasi perusahaan) ---\n"
            f"{global_persona}\n"
            f"----------------------------------------------------------------\n"
            f"Patuhi karakter dan gaya komunikasi persona organisasi di atas secara konsisten pada setiap balasan.\n"
        )

    if division_persona:
        system_prompt += (
            f"\n--- KONTEKS & PERAN DIVISI: {division_name} ({division_code}) ---\n"
            f"{division_persona}\n"
            f"----------------------------------------------------------------\n"
            f"Patuhi fokus dan perspektif kerja Divisi {division_name} di atas secara konsisten.\n"
        )

    # --- KATALOG SKILL & SPESIALISASI DINAMIS (SELECTIVE SKILL INJECTION) ---
    try:
        from database import get_skills
        active_skills = get_skills(enabled_only=True)
    except Exception as e:
        logger.warning(f"Gagal memuat skill dari database: {e}")
        active_skills = []

    if active_skills:
        matched_skills, other_skills = select_relevant_skills(
            query=chat_req.message,
            history=chat_req.history,
            skills=active_skills,
            explicit_skill=explicit_skill_keyword
        )

        system_prompt += (
            "\n\n## PANDUAN KEAHLIAN / SKILL KHUSUS (STANDAR OPERASIONAL PROSEDUR)\n"
            "Berikut adalah panduan keahlian dan SOP teknis modul spesialisasi organisasi.\n"
            "HIRARKI PRIORITAS ATURAN:\n"
            "1. **SKILL (SOP Teknis Modul)**: Memiliki prioritas TERTINGGI untuk urusan teknis SAP, standar coding/penamaan, referensi tabel/T-code, dan alur investigasi modul.\n"
            "2. **PERSONA ORGANISASI**: Mengatur identitas dasar peran asisten, kepatuhan data, dan tone perusahaan.\n"
            "3. **PREFERENSI PRIBADI PENGGUNA**: Mengatur penyesuaian gaya penyampaian user, tanpa boleh melanggar SOP Teknis Skill maupun Persona Organisasi.\n\n"
        )

        if matched_skills:
            system_prompt += (
                "Berdasarkan topik permintaan pengguna saat ini, modul panduan berikut ini AKTIF dan WAJIB dipatuhi secara ketat:\n"
            )
            for sk in matched_skills:
                system_prompt += (
                    f"\n### [SKILL AKTIF] {sk['name']}\n"
                    f"**Deskripsi:** {sk['description']}\n"
                    f"**Pedoman & SOP:**\n"
                    f"{sk['content']}\n"
                )
        else:
            system_prompt += (
                "Tidak ada modul spesialisasi teknis khusus yang relevan langsung untuk permintaan saat ini. Jawablah sesuai konteks obrolan secara efisien.\n"
            )

        if other_skills:
            system_prompt += (
                "\n*Modul spesialisasi lain yang terdaftar di sistem (dapat dipicu otomatis dengan kata kunci atau `/skill <nama>`):*\n"
            )
            for sk in other_skills:
                tag_str = f" [Tags: {sk.get('tags')}]" if sk.get('tags') else ""
                system_prompt += f"- **{sk['name']}**{tag_str}: {sk['description']}\n"

        system_prompt += "\n----------------------------------------------------------------\n"

    # ------------------------------------------------------------------
    # BATAS AKHIR BAGIAN STABIL
    #
    # Semua di bawah ini berbeda antar pengguna atau antar permintaan, jadi
    # ditulis paling akhir agar tidak merusak awalan yang dapat di-cache.
    # ------------------------------------------------------------------
    panjang_stabil = len(system_prompt)

    now_real = datetime.now()

    # Deskripsi role diambil dari master roles agar LLM memahami
    # konteks peran (termasuk role kustom buatan admin) tanpa perlu hardcode di sini.
    role_descriptions = []
    try:
        from database import get_role_by_code
        for r_code in roles_list:
            r_meta = get_role_by_code(r_code)
            if r_meta and r_meta.get("label"):
                desc = r_meta.get("description") or ""
                role_descriptions.append(f"{r_meta['label']}" + (f" ({desc})" if desc else ""))
            else:
                role_descriptions.append(r_code)
    except Exception as e:
        logger.warning(f"Gagal mengambil deskripsi role untuk konteks prompt: {e}")
        role_descriptions = list(roles_list)

    konteks = [
        "\n\n## KONTEKS PERMINTAAN INI\n",
        f"- Role pengguna: {', '.join(role_descriptions)}\n",
        f"- Tanggal sistem saat ini (real-world): {now_real.strftime('%d.%m.%Y')} (format SAP: {now_real.strftime('%Y%m%d')}). Gunakan tanggal riil ini bila membuat dokumen atau transaksi. HINDARI menggunakan tahun masa depan (seperti 2028) bila tool get_server_date membaca tanggal anomali dari tabel USR02 testing.\n",
        "- Hak akses & otorisasi operasi: Dikelola langsung oleh MCP Gateway / target sistem backend. Anda diizinkan mengeksekusi operasi baca maupun tulis yang diminta pengguna sesuai ketersediaan tool MCP. Bila sistem target menolak karena batasan hak akses, teruskan penjelasan respon teknis dari sistem tersebut secara transparan.\n",
        f"- Sumber data yang tersedia: {inventory_line}\n",
    ]
    if unavailable_labels:
        konteks.append(
            f"- Sumber yang SAAT INI TIDAK DAPAT DIAKSES (gangguan koneksi gateway): {', '.join(unavailable_labels)}. "
            "Jangan pernah mengaku telah mengecek sumber ini atau menampilkan hasil seolah-olah dari sumber ini. "
            "Bila pengguna meminta data dari sumber tersebut, katakan terus terang bahwa sumbernya sedang tidak dapat diakses.\n"
        )
    if target_srv.startswith("sql:"):
        konteks.append(
            f"- Target Sistem Aktif yang Dipilih Pengguna: **SQL DATABASE**\n"
            f"- Server SQL Target Aktif: **{sql_server_name}**\n"
            f"- INSTRUKSI TEGAS: Pengguna secara tegas memilih target koneksi ke **SQL Database ({sql_server_name})**.\n"
            f"  Segala permintaan data, pengecekan tabel/skema/view/kolom, atau query WAJIB dijalankan ke server SQL {sql_server_name} menggunakan tool SQL (`sql__*`).\n"
            f"  DILARANG berasumsi ke sistem SAP, DILARANG memanggil tool SAP, dan DILARANG menyebut 'Data langsung dari sistem SAP'!\n"
        )
    elif has_sap:
        konteks.append(
            f"- Target Sistem SAP Terhubung: **{sap_server_name}** (SID: {sap_sid})\n"
            f"- PENTING: Header '📦 **Data langsung dari sistem {sap_server_name}**' HANYA dipakai jika pengguna meminta data live dari sistem SAP.\n"
            f"  Jika pengguna meminta dokumen RAG/SOP/Knowledge, FOKUSLAH PENUH PADA RAG, DILARANG MENYEBUTKAN SISTEM SAP ATAU SERVER TERPILIH, dan gunakan '📚 **Data langsung dari Dokumen RAG: ...**' (atau tanpa header bila dokumen tidak ditemukan).\n"
            f"  Jika pengguna meminta data Email, gunakan '📬 **Data langsung dari Layanan Email**' dan jangan sebutkan sistem SAP.\n"
            f"  Jika pengguna meminta data SQL, gunakan '📦 **Data langsung dari database SQL: {sql_server_name}**' dan jangan sebutkan sistem SAP.\n"
        )
    elif not sap_target:
        konteks.append(
            "- Tidak ada target SAP yang dipilih untuk permintaan ini. Percakapan umum dan "
            "konektor lain tetap dapat digunakan. Untuk data live SAP, minta pengguna "
            "memilih target SAP terlebih dahulu.\n"
        )
    else:
        konteks.append(
            "- CATATAN: Koneksi ke server MCP SAP sedang TERPUTUS. Beritahu pengguna bila "
            "mereka meminta data live SAP, namun tetap layani permintaan lain yang tidak "
            "membutuhkan SAP.\n"
        )
    if not has_rag:
        konteks.append("- CATATAN: Koneksi ke server RAG sedang TERPUTUS.\n")

    clean_job_level = (job_level or "staff").strip().lower()
    if clean_job_level not in LEVEL_PERSONA_GUIDES:
        clean_job_level = "staff"

    level_label = {"staff": "Staff / Pelaksana", "leader": "Leader / Supervisor", "manager": "Manager / Head"}.get(clean_job_level, clean_job_level.title())

    try:
        from database import compute_user_rag_tags
        effective_rag_tags = compute_user_rag_tags(division_code, clean_job_level, rag_allowed_tags)
    except Exception as e:
        logger.warning(f"Gagal menghitung tag RAG: {e}")
        effective_rag_tags = [rag_allowed_tags] if rag_allowed_tags else ["ALL"]

    tags_str = ", ".join(effective_rag_tags)

    level_div_notes = [
        f"- TINGKAT JABATAN PENGGUNA: {clean_job_level.upper()} ({level_label}).\n",
        f"  - PANDUAN PERSONA TINGKAT JABATAN: {LEVEL_PERSONA_GUIDES[clean_job_level]}\n",
    ]
    if division_code and division_data:
        level_div_notes.append(f"- AFILIASI DIVISI PENGGUNA: Divisi {division_name} ({division_code}).\n")
    level_div_notes.append(
        f"  - KEBIJAKAN AKSES DOKUMEN / RAG: Tag dokumen yang berhak diakses (berdasarkan divisi dan tingkat jabatan): [{tags_str}]. "
        f"Patuhi wewenang dokumen ini dan hindari menyajikan informasi di luar lingkup tag tersebut.\n"
    )
    konteks.append("".join(level_div_notes))

    if personal_persona:
        konteks.append(
            f"\n--- PREFERENSI PRIBADI PENGGUNA INI (penyesuaian di atas persona organisasi & divisi) ---\n"
            f"{personal_persona}\n"
            f"------------------------------------------------------------------------------\n"
        )
        if global_persona or division_persona:
            konteks.append(
                "CARA MENGGABUNGKAN: patuhi persona organisasi dan divisi sebagai dasar, lalu terapkan "
                "preferensi pribadi pengguna di atasnya. Bila keduanya bertentangan pada hal "
                "yang sama (misal gaya bahasa atau panjang jawaban), preferensi pribadi yang "
                "menang — KECUALI menyangkut aturan keakuratan data, keamanan, atau kepatuhan, "
                "yang selalu mengikuti persona organisasi dan wewenang divisi.\n"
            )
        else:
            konteks.append("Patuhi preferensi di atas secara konsisten pada setiap balasan.\n")

    system_prompt += "".join(konteks)

    logger.info(
        f"Prompt: {panjang_stabil} karakter bagian stabil (dapat di-cache) + "
        f"{len(system_prompt) - panjang_stabil} karakter konteks per permintaan."
    )

    messages = [SystemMessage(content=system_prompt)]

    # Anggaran riwayat ditegakkan di sini agar berlaku untuk semua pemanggil,
    # bukan bergantung pada berapa banyak yang dikirim klien.
    trimmed_history, trim_stats = trim_history(
        chat_req.history,
        token_budget=settings.history_token_budget,
        verbatim_turns=settings.history_verbatim_turns,
    )
    if trim_stats["before"] != trim_stats["after"]:
        logger.info(
            f"Riwayat dipangkas: ~{trim_stats['before']} -> ~{trim_stats['after']} token "
            f"({trim_stats['dropped']} pesan dibuang, {trim_stats['compacted']} dipadatkan)."
        )

    for msg in trimmed_history:
        role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
        content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", None)
        if not content:
            continue
        if role == "user":
            messages.append(HumanMessage(content=content))
        elif role in ("assistant", "ai"):
            messages.append(AIMessage(content=content))
            
    # --- LAMPIRAN PENGGUNA ---
    # Dokumen disisipkan sebagai teks konteks; gambar dikirim sebagai bagian
    # multimodal. Bila model tidak mendukung gambar, permintaan diulang tanpa
    # gambar agar percakapan tetap berjalan (lihat _invoke_with_vision_fallback).
    attachment_images = []
    user_content = chat_req.message

    if getattr(chat_req, "attachment_ids", None):
        from database import load_uploads
        from uploads import build_context_blocks

        loaded = load_uploads(chat_req.attachment_ids[:5], username)
        if loaded:
            text_block, attachment_images = build_context_blocks(loaded)
            names = ", ".join(item["filename"] for item in loaded)
            logger.info(f"Menyertakan {len(loaded)} lampiran sebagai konteks: {names}")
            await report("reading", f"Reading attachments ({len(loaded)} files)…" if is_en else f"Membaca lampiran ({len(loaded)} berkas)…")

            if text_block:
                user_content = (
                    f"{chat_req.message}\n\n"
                    f"=== LAMPIRAN DARI PENGGUNA ===\n{text_block}\n"
                    f"=== AKHIR LAMPIRAN ===\n\n"
                    f"Gunakan isi lampiran di atas untuk menjawab. Bila jawaban berasal dari "
                    f"lampiran, sebutkan nama berkasnya."
                )
            if attachment_images:
                daftar = ", ".join(img["filename"] for img in attachment_images)
                user_content += f"\n\n(Pengguna melampirkan gambar: {daftar})"

    if attachment_images:
        parts = [{"type": "text", "text": user_content}]
        for image in attachment_images:
            parts.append({"type": "image_url", "image_url": {"url": image["data_url"]}})
        messages.append(HumanMessage(content=parts))
    else:
        messages.append(HumanMessage(content=user_content))

    # 5. Agentic Loop
    sources = []
    max_iterations = MAX_ITERATIONS
    iteration = 0
    rag_call_count = 0
    executed_tool_signatures = set()
    table_query_counts = {}

    # --- Grounded Analysis: klasifikasi intent & buat plan ---
    _has_attachments = bool(getattr(chat_req, "attachment_ids", None))
    _analysis_intent = classify_request(
        chat_req.message,
        target_server=target_srv,
        has_attachments=_has_attachments,
        history=chat_req.history,
    )
    _mode_analysis_depth = (active_mode or {}).get("analysis_depth") or "auto"
    if _mode_analysis_depth == "deep" and _analysis_intent.needs_live_data:
        _analysis_intent.kind = "deep_analysis"
        _analysis_intent.depth = "deep"
    _analysis_plan = build_investigation_plan(_analysis_intent, chat_req.message)
    _analysis_state = AnalysisState(intent=_analysis_intent, plan=_analysis_plan)
    needs_rag_evidence = rag_requested or (
        _analysis_intent.needs_live_data and "rag" in _analysis_intent.required_sources
    )
    _evidence_gate_retries = 0
    _MAX_EVIDENCE_GATE_RETRIES = 2
    _require_evidence = (active_mode or {}).get("require_evidence") is not False
    _max_review_cycles = int((active_mode or {}).get("max_review_cycles") or 0)
    # Deep analysis tetap mendapat satu review secara default; mode admin dapat
    # mengaktifkan review untuk seluruh request detail hingga tiga siklus.
    if _analysis_intent.kind == "deep_analysis":
        _max_review_cycles = max(1, min(_max_review_cycles, 3))
    _configured_rag_budget = (active_mode or {}).get("rag_call_budget")
    defer_response_stream = needs_rag_evidence or _analysis_intent.kind in ("grounded_lookup", "deep_analysis")

    def _current_rag_budget() -> int:
        if _configured_rag_budget is not None:
            try:
                return max(0, min(int(_configured_rag_budget), 8))
            except (TypeError, ValueError):
                pass
        return get_rag_budget(_analysis_state)

    if _analysis_intent.kind == "deep_analysis":
        answer_contract = build_final_answer_contract(_analysis_intent)
        messages.append(HumanMessage(
            content=f"SISTEM — KONTRAK JAWABAN ANALISIS: {answer_contract}"
        ))

    logger.info(
        f"Analysis policy: kind={_analysis_intent.kind}, "
        f"required_sources={_analysis_intent.required_sources}, "
        f"plan_requirements={len(_analysis_plan.requirements)}"
    )

    # Bangun rencana langkah checklist agar UI langsung menampilkan semua checkpoint
    # (selesai, berjalan, menunggu) secara rapi seperti gaya Antigravity / Claude.
    _source_plan_labels = {
        "email": ("Checking email service", "Memeriksa layanan email"),
        "sap": ("Retrieving SAP system data", "Mengambil data sistem SAP"),
        "sql": ("Querying SQL database", "Membaca data dari database SQL"),
        "rag": ("Searching knowledge base (SOP)", "Mencari referensi dokumen (SOP)"),
    }
    _planned_steps = [
        {
            "id": "plan-analyze",
            "stage": "thinking",
            "label": "Analyzing question" if is_en else "Menganalisis pertanyaan",
            "server": "",
        }
    ]
    if _analysis_intent.kind in ("grounded_lookup", "deep_analysis"):
        _req_sources = list(_analysis_intent.required_sources or [])
        if _req_sources:
            for _src in _req_sources:
                _s_key = str(_src).lower().strip()
                _lbl_en, _lbl_id = _source_plan_labels.get(
                    _s_key,
                    (f"Retrieving {_s_key.upper()} data", f"Mengambil data {_s_key.upper()}"),
                )
                _planned_steps.append({
                    "id": f"plan-tool-{_s_key}",
                    "stage": "tool",
                    "label": _lbl_en if is_en else _lbl_id,
                    "server": _s_key,
                })
        else:
            _planned_steps.append({
                "id": "plan-tool-generic",
                "stage": "tool",
                "label": "Retrieving live system data" if is_en else "Mengambil data sistem",
                "server": "",
            })
    _planned_steps.append({
        "id": "plan-formulate",
        "stage": "thinking",
        "label": "Formulating response" if is_en else "Menyusun jawaban dari data",
        "server": "",
    })
    if _analysis_intent.kind == "deep_analysis":
        _planned_steps.append({
            "id": "plan-review",
            "stage": "reviewing",
            "label": "Reviewing answer quality" if is_en else "Memeriksa kualitas jawaban",
            "server": "",
        })

    # Progres tahapan investigasi spesifik sekaligus kirim daftar rencana langkah
    if _analysis_intent.kind in ("grounded_lookup", "deep_analysis"):
        _stage_label = (
            "Planning investigation…" if is_en
            else "Menyusun rencana investigasi…"
        )
        await report("investigating", _stage_label, 0, plan=_planned_steps)
    else:
        await report(
            "thinking",
            "Analyzing question…" if is_en else "Menganalisis pertanyaan…",
            1,
            plan=_planned_steps,
        )

    # Suntikkan panduan strategi query per domain
    _strategy_text = build_strategy_guidance(_analysis_intent, _analysis_plan)
    if _strategy_text:
        messages.append(HumanMessage(
            content=f"SISTEM — PANDUAN INVESTIGASI:\n{_strategy_text}"
        ))

    while iteration < max_iterations:
        iteration += 1
        await report(
            "thinking",
            ("Analyzing question…" if iteration == 1 else "Formulating response…") if is_en
            else ("Menganalisis pertanyaan…" if iteration == 1 else "Menyusun jawaban dari data…"),
            iteration,
        )
        active_primary = llm_primary_auto
        active_fallback = llm_fallback_auto
        
        try:
            response = await call_model(active_primary, messages)
        except Exception as primary_err:
            vision_retry_ok = False
            # Model yang tidak mendukung gambar menolak seluruh permintaan.
            # Ulangi tanpa gambar agar pertanyaannya tetap terjawab.
            if attachment_images and _looks_like_vision_error(primary_err):
                logger.warning(
                    f"Model menolak lampiran gambar ({primary_err}); mengulang tanpa gambar."
                )
                messages = _strip_images(messages)
                attachment_images = []
                try:
                    response = await call_model(active_primary, messages)
                except Exception as retry_err:
                    primary_err = retry_err
                else:
                    # Berhasil tanpa gambar; lanjutkan ke pemrosesan
                    # respons seperti biasa, jangan panggil model lagi.
                    vision_retry_ok = True
            if not vision_retry_ok:
                logger.warning(f"Model utama ({primary_model_name}) gagal: {primary_err}. Menjajal model fallback ({fallback_model_name})...")
                try:
                    response = await call_model(active_fallback, messages)
                except Exception as fallback_err:
                    logger.warning(f"Model fallback dengan tool binding gagal: {fallback_err}. Menjajal fallback plain prompt tanpa tools...")
                    try:
                        # Retry terakhir dengan model fallback tanpa tool binding (mengatasi model gratis yg tdk support function calling)
                        response = await call_model(llm_fallback, messages)
                    except Exception as e:
                        err = str(e)
                        logger.error(f"LLM primary and fallback invoke error: {err}")
                        low = err.lower()
                        if "429" in err or "rate limit" in low or "resource_exhausted" in low:
                            reply_text = (
                                "⚠️ **Batas Kuota / Rate Limit Terlampaui (429)**\n\n"
                                "Model AI gratis OpenRouter sedang mengalami pembatasan rate limit (terlalu banyak permintaan per menit).\n\n"
                                "**Solusi:**\n"
                                "1. Tunggu 20-30 detik lalu ulangi pertanyaan Anda.\n"
                                "2. Atau ganti **Primary / Fallback AI Model** di menu **Admin Dashboard > Settings** ke model lain (misal: `openrouter/auto`, `google/gemini-2.0-flash-exp:free`, `meta-llama/llama-3.3-70b-instruct:free`, dll.) atau gunakan API Key berbayar untuk kapasitas tanpa batas.\n\n"
                                f"_Detail error provider:_ `{err[:250]}`"
                            )
                        elif "402" in err or "credit" in low or "insufficient" in low or "quota" in low:
                            reply_text = (
                                "⚠️ **Layanan AI tidak tersedia (402)**\n\n"
                                "Panggilan ke model AI utama maupun fallback gagal karena **saldo/kuota OpenRouter habis** (error 402). "
                                "Silakan periksa saldo kredit akun OpenRouter atau perbarui pilihan model pada Admin Dashboard.\n\n"
                                "_Catatan: koneksi RAG & MCP SAP sendiri berfungsi normal._"
                            )
                        else:
                            reply_text = (
                                "⚠️ **Kesalahan Layanan AI**\n\n"
                                f"Gagal memanggil model AI (Utama & Fallback): {err[:300]}"
                            )
                        return ChatResponse(reply=reply_text, sources=sources)
        messages.append(response)
        
        if not response.tool_calls:
            raw_content = _extract_text(response.content)
            
            # Cek apakah LLM mencoba menulis panggilan tool dalam teks alih-alih function call native
            # Pola seperti: sap__read_table({"table": "AUFK"}) atau rag__rag_search({"query": "..."})
            text_tool_match = re.search(r'(?:call:\s*)?([a-zA-Z0-9_]+__[a-zA-Z0-9_]+)\s*\(\s*({.*?})\s*\)', raw_content, flags=re.DOTALL)
            if text_tool_match and iteration < max_iterations:
                t_name = text_tool_match.group(1)
                t_args_str = text_tool_match.group(2)
                server_name = None
                try:
                    t_args = json.loads(t_args_str)
                    logger.info(f"Fallback Text Parser mendeteksi tool call: {t_name} dengan argumen {t_args}")
                    
                    server_name, actual_tool_name = t_name.split("__", 1)
                    if allowed_connectors is not None and server_name not in allowed_connectors:
                        messages.append(HumanMessage(content=(
                            f"SISTEM: Konektor {server_name.upper()} tidak aktif untuk permintaan ini. "
                            "Jangan panggil gateway atau mengaku telah membaca datanya."
                        )))
                        continue
                    if server_name == "rag":
                        if rag_call_count >= 2:
                            messages.append(HumanMessage(content="SISTEM: Batas siklus penelusuran RAG tercapai. Dokumen yang terkumpul sudah memadai. Segera tuliskan jawaban akhir lengkap untuk pengguna sekarang."))
                            continue
                        rag_call_count += 1
                    if server_name == "sap":
                        active_target = sap_target
                        if not has_sap_credential:
                            logger.warning(f"Akses SAP diblokir untuk user '{username}': belum mengonfigurasi kredensial pribadi untuk '{active_target}'.")
                            messages.append(HumanMessage(
                                content=(
                                    f"SISTEM: Eksekusi tool SAP dibatalkan karena pengguna '{username}' belum mengonfigurasi "
                                    f"kredensial SAP pribadi untuk target '{active_target}'. "
                                    "Kepatuhan keamanan mewajibkan setiap operasi SAP dijalankan menggunakan akun SAP pengguna masing-masing. "
                                    "Sampaikan kepada pengguna untuk membuka menu Pengaturan Akun (Settings -> Akun SAP) "
                                    "dan memasukkan username serta password SAP mereka."
                                )
                            ))
                            continue
                    # Yang mengalir tadi adalah panggilan tool berbentuk teks,
                    # bukan jawaban untuk pengguna.
                    await reset_stream()
                    await report("tool", _describe_tool(server_name, actual_tool_name, t_args, is_en=is_en), iteration, server=server_name)
                    tool_result = await mcp_manager.call_tool(
                        server_name,
                        actual_tool_name,
                        t_args,
                        sap_target=sap_target,
                        sap_credentials=user_sap_credentials,
                        sql_target=sql_target,
                        user_id=oidc_sub,
                    )
                    
                    _raise_if_sap_credential_rejected(server_name, tool_result)
                    res_str = ""
                    if tool_result.content:
                        res_str = "\n".join([item.text for item in tool_result.content if item.text])
                    if tool_result.is_error:
                        res_str = f"Execution Error: {res_str or tool_result.content}"

                    # Catat evidence dari jalur text-based tool call
                    _text_ev = validate_evidence(
                        server=server_name, tool=actual_tool_name,
                        content=res_str, is_error=bool(tool_result.is_error),
                        args=t_args,
                    )
                    record_tool_evidence(_analysis_state, _text_ev)

                    source_type = server_name.upper() if server_name in ("sap", "sql", "email", "rag") else f"MCP ({server_name.upper()})"
                    if server_name != "rag" or _text_ev.success:
                        sources.append(SourceReference(
                            type=source_type,
                            name=f"Tool: {actual_tool_name}",
                            content=res_str[:500] if len(res_str) > 500 else res_str
                        ))
                    
                    sap_prompt_hint = ""
                    if server_name == "sap" and (tool_result.is_error or is_sap_credential_error(res_str) or "error" in res_str.lower() or "gagal" in res_str.lower()):
                        sap_prompt_hint = (
                            "\n\n[SISTEM]: Pemanggilan tool MCP SAP mengalami kendala. "
                            "DILARANG KERAS mengatakan sistem SAP offline! "
                            "Sampaikan hasil error aktual dari MCP di atas secara transparan dan terjemahkan ke bahasa pengguna "
                            "(misal: kredensial salah, username/password ditolak, otorisasi kurang, atau akun terkunci). "
                            "Berikan panduan tindak lanjut yang tepat bagi pengguna (seperti mengecek kredensial di Settings)."
                        )
                    
                    rag_hint = (
                        "\n\n[SISTEM]: Akses isi dokumen ditolak. Jangan mengaku telah membaca dokumen atau merangkum isinya. Sampaikan keterbatasan akses secara jujur."
                        if server_name == "rag" and not _text_ev.success else ""
                    )
                    messages.append(HumanMessage(
                        content=f"Hasil eksekusi {t_name}: {res_str}{sap_prompt_hint}{rag_hint}\n\nLanjutkan dengan menjawab pertanyaan pengguna dalam Bahasa Indonesia atau panggil tool berikutnya jika perlu."
                    ))
                    continue
                except SapCredentialRejected as exc:
                    raise _sap_credential_error(sap_target) from exc
                except Exception as parse_ex:
                    if server_name == "sap" and is_sap_credential_error(sap_error_text(parse_ex)):
                        raise _sap_credential_error(sap_target) from parse_ex
                    logger.warning(f"Gagal mem-parse text-based tool call: {parse_ex}")

            # Model kadang membocorkan penalaran alih-alih menjawab. Dorong sekali
            # untuk menulis jawaban akhir — tanpa memaksa pemanggilan tool SAP,
            # karena permintaan yang sedang diproses belum tentu soal data SAP.
            leaked = response.content.lower() if isinstance(response.content, str) else ""
            if iteration == 1 and any(
                marker in leaked
                for marker in ("thinking process", "identify available tools", "we need to answer")
            ):
                logger.info("Model membocorkan proses berpikir alih-alih menjawab. Meminta jawaban akhir...")
                await reset_stream()
                if _analysis_intent.required_sources == ["rag"]:
                    intent_hint = "Fokus pada pencarian dokumen/SOP/Knowledge di RAG. Jika tidak ditemukan, sampaikan secara jujur tanpa mengarang atau menyebut SAP."
                elif _analysis_intent.required_sources == ["email"]:
                    intent_hint = "Fokus pada data email. Panggil tool email bila belum, jangan sebut sistem SAP."
                elif _analysis_intent.required_sources == ["sql"]:
                    intent_hint = "Fokus pada database SQL. Panggil tool SQL bila belum, jangan sebut sistem SAP."
                elif "sap" in _analysis_intent.required_sources:
                    intent_hint = "Bila permintaan membutuhkan data live SAP, panggil tool SAP yang sesuai terlebih dahulu; bila tidak, jawab langsung."
                else:
                    intent_hint = "Jawab langsung pertanyaan pengguna secara spesifik tanpa memanggil tool yang tidak diperlukan."
                messages.append(HumanMessage(
                    content=(
                        f"SISTEM: Jangan tampilkan analisis internal berbahasa Inggris. Tuliskan jawaban "
                        f"akhir untuk pengguna dalam Bahasa Indonesia secara spesifik sesuai permintaan. {intent_hint}"
                    )
                ))
                continue

            reply_text = raw_content
            if reply_text.strip():
                # Untuk lookup/analisis live, jawaban teks tidak boleh diterima
                # sebelum evidence yang diwajibkan benar-benar tersedia.
                gate = evaluate_evidence_sufficiency(_analysis_state)
                if not gate.passed and _evidence_gate_retries < _MAX_EVIDENCE_GATE_RETRIES:
                    _evidence_gate_retries += 1
                    await report(
                        "investigating",
                        (f"Collecting more evidence (attempt {_evidence_gate_retries})…" if is_en
                         else f"Mengumpulkan bukti tambahan (percobaan {_evidence_gate_retries})…"),
                        iteration,
                    )
                    _analysis_state.gate_retries = _evidence_gate_retries
                    logger.info(
                        f"Evidence gate menolak draft (retry {_evidence_gate_retries}): "
                        f"missing={gate.missing_sources}"
                    )
                    await reset_stream()
                    retry_instruction = build_retry_instruction(_analysis_state, gate)
                    messages.append(HumanMessage(content=retry_instruction))
                    continue
                if not gate.passed:
                    # Budget retry habis: izinkan hanya jawaban parsial yang jujur,
                    # bukan draft lama yang berpotensi mengarang data.
                    await reset_stream()
                    missing = ", ".join(s.upper() for s in gate.missing_sources)
                    messages.append(HumanMessage(content=(
                        "SISTEM: Batas upaya pengambilan bukti tercapai. Susun jawaban "
                        f"parsial berdasarkan bukti yang tersedia. Nyatakan secara eksplisit bahwa "
                        f"data dari {missing} belum berhasil diperoleh, jangan menyebut angka/fakta "
                        "yang tidak didukung, dan jelaskan keterbatasannya."
                    )))
                    # Beri satu iterasi sintesis parsial tanpa memicu gate lagi.
                    _analysis_intent.kind = "direct"
                    continue

                # Quality gate — review struktur dan angka (maks sesuai konfigurasi)
                if _analysis_intent.kind == "deep_analysis" and _analysis_state.review_count < _max_review_cycles:
                    quality = review_answer(
                        reply_text,
                        _analysis_state.evidence,
                        depth=_analysis_intent.depth,
                    )
                    if not quality.passed and quality.revision_instruction:
                        _analysis_state.review_count += 1
                        await report(
                            "reviewing",
                            (f"Reviewing answer quality (cycle {_analysis_state.review_count})…" if is_en
                             else f"Memeriksa kualitas jawaban (siklus {_analysis_state.review_count})…"),
                            iteration,
                        )
                        logger.info(
                            f"Quality review gagal (cycle {_analysis_state.review_count}): "
                            f"issues={quality.issues}, unsupported={quality.unsupported_numbers}"
                        )
                        await reset_stream()
                        messages.append(HumanMessage(content=(
                            f"SISTEM — QUALITY REVIEW: {quality.revision_instruction} "
                            "Perbaiki jawaban Anda sesuai instruksi di atas."
                        )))
                        continue

                break
            if iteration < max_iterations:
                await reset_stream()
                messages.append(HumanMessage(
                    content="Tolong tuliskan jawaban akhir dalam teks biasa (bahasa Indonesia) berdasarkan informasi yang sudah tersedia di atas."
                ))
                continue
            reply_text = "Maaf, saya belum bisa merumuskan jawaban. Silakan ulangi atau perjelas pertanyaan Anda."
            break
            
        # Model kadang menuliskan sedikit teks sebelum memanggil tool; teks itu
        # bukan jawaban akhir sehingga tidak boleh tertinggal di layar.
        await reset_stream()
        pemakaian["tool_calls"] += len(response.tool_calls)

        for tool_call in response.tool_calls:
            tool_name = tool_call["name"]
            tool_args = tool_call["args"]
            tool_id = tool_call["id"]
            
            logger.info(f"Agent memanggil tool: {tool_name} dengan argumen {tool_args}")

            # Deteksi & cegah panggilan tool duplikat yang persis sama
            try:
                tool_sig = f"{tool_name}:{json.dumps(tool_args or {}, sort_keys=True)}"
            except Exception:
                tool_sig = f"{tool_name}:{str(tool_args)}"

            if tool_sig in executed_tool_signatures:
                logger.info(f"Panggilan tool duplikat diabaikan: {tool_sig}")
                messages.append(ToolMessage(
                    content="SISTEM: Panggilan tool dengan parameter ini sudah pernah dijalankan pada langkah sebelumnya. Gunakan data yang sudah diperoleh di atas untuk segera menuliskan jawaban akhir yang lengkap untuk pengguna.",
                    tool_call_id=tool_id
                ))
                continue
            executed_tool_signatures.add(tool_sig)
            
            if tool_name not in tool_map:
                error_msg = f"Error: Tool {tool_name} tidak ditemukan."
                messages.append(ToolMessage(content=error_msg, tool_call_id=tool_id))
                continue
                
            mapping = tool_map[tool_name]
            server_name = mapping["server"]
            mcp_name = mapping["mcp_name"]

            # Batasi query berulang ke tabel SAP yang sama (maksimal 2 kali per tabel dalam satu percakapan)
            if server_name == "sap" and mcp_name in ("read_table", "sap_read_table"):
                table_target = str(tool_args.get("table") or tool_args.get("table_name") or "").upper().strip()
                if table_target:
                    table_count = table_query_counts.get(table_target, 0) + 1
                    table_query_counts[table_target] = table_count
                    if table_count > 2:
                        logger.info(f"Membatasi query berulang ke tabel {table_target} (sudah {table_count-1} kali). Mendorong model untuk merangkum.")
                        messages.append(ToolMessage(
                            content=f"SISTEM: Tabel {table_target} sudah diperiksa sebanyak {table_count-1} kali pada langkah sebelumnya dan seluruh data yang ada sudah diberikan di atas. DILARANG melakukan query ulang ke tabel {table_target}. Segera tuliskan kesimpulan dan jawaban akhir yang lengkap untuk pengguna sekarang.",
                            tool_call_id=tool_id
                        ))
                        continue

            # Pembatasan siklus RAG berulang (maksimal 2 pemanggilan RAG per respons)
            if server_name == "rag" and rag_call_count >= 2:
                logger.info(f"Membatasi siklus RAG berulang (sudah {rag_call_count} kali panggilan RAG). Meminta model langsung merangkum jawaban akhir.")
                messages.append(ToolMessage(
                    content="Batas siklus penelusuran RAG tercapai. Dokumen dan konteks yang diperoleh sudah memadai. Segera tuliskan rangkuman dan jawaban akhir yang lengkap untuk pengguna dalam Bahasa Indonesia sekarang.",
                    tool_call_id=tool_id
                ))
                continue

            if server_name == "sap":
                active_target = sap_target
                if not has_sap_credential:
                    logger.warning(f"Akses SAP diblokir untuk user '{username}': belum mengonfigurasi kredensial pribadi untuk '{active_target}'.")
                    messages.append(ToolMessage(
                        content=(
                            f"Akses SAP Ditolak: Kredensial SAP pribadi belum dikonfigurasi untuk akun '{username}' pada server target '{active_target}'. "
                            "Setiap pemanggilan data atau transaksi SAP wajib dijalankan menggunakan kredensial SAP masing-masing pengguna. "
                            "Silakan buka menu Pengaturan Akun (Settings -> Akun SAP) untuk memasukkan username dan password SAP Anda."
                        ),
                        tool_call_id=tool_id
                    ))
                    continue
            
            try:
                await report("tool", _describe_tool(server_name, mcp_name, tool_args, is_en=is_en), iteration, server=server_name)
                result = await mcp_manager.call_tool(
                    server_name,
                    mcp_name,
                    tool_args,
                    sap_target=sap_target,
                    sap_credentials=user_sap_credentials,
                    sql_target=sql_target,
                    user_id=oidc_sub,
                )
                _raise_if_sap_credential_rejected(server_name, result)
                texts = []
                if result.content:
                    for c in result.content:
                        if hasattr(c, "text"):
                            texts.append(c.text)
                        else:
                            texts.append(str(c))
                if result.is_error and not texts:
                    texts.append(f"Execution Error: {result}")
                            
                content_str = "\n".join(texts)

                # Validasi dan catat substansi hasil tool ke evidence ledger.
                # Semua domain memakai bentuk EvidenceItem yang seragam.
                evidence = validate_evidence(
                    server=server_name,
                    tool=mcp_name,
                    content=content_str,
                    is_error=bool(result.is_error),
                    args=tool_args,
                )
                record_tool_evidence(_analysis_state, evidence)
                logger.info(
                    f"Evidence recorded: server={evidence.server}, tool={evidence.tool}, "
                    f"success={evidence.success}, rows={evidence.row_count}, "
                    f"docs={evidence.document_count}, truncated={evidence.truncated}"
                )

                if server_name == "rag":
                    rag_call_count += 1
                    is_rag_not_found = (
                        not evidence.success
                        or any(k in content_str.lower() for k in (
                            "not_found", "tidak ditemukan", "no matching", "no results",
                            "tidak ada dokumen", "empty", "no relevant documents"
                        ))
                    )
                    if evidence.success and not is_rag_not_found and (rag_call_count >= 2 or (mcp_name == "rag_answer" and ('"status": "found"' in content_str or '"status":"found"' in content_str))):
                        content_str += (
                            "\n\n[SISTEM]: Informasi dari dokumen SOP / basis pengetahuan RAG sudah memadai. "
                            "Segera susun jawaban akhir yang lengkap dan rapi dalam Bahasa Indonesia untuk pengguna sekarang "
                            "diawali '📚 **Data langsung dari Dokumen RAG: [Judul Dokumen]**' tanpa memanggil tool RAG tambahan atau tool sistem lain. "
                            "DILARANG menyertakan data SAP atau server SAP terpilih."
                        )
                    elif is_rag_not_found:
                        content_str += (
                            "\n\n[SISTEM - ATURAN JUJUR RAG]: Dokumen atau SOP yang dicari TIDAK DITEMUKAN di database RAG. "
                            "DILARANG KERAS berpura-pura tahu atau mengarang/berhalusinasi seolah-olah mengetahui isi SOP internal perusahaan! "
                            "Jawab secara JUJUR dan eksplisit kepada pengguna bahwa dokumen/SOP tersebut tidak ditemukan di dalam basis pengetahuan (RAG Knowledge). "
                            "DILARANG memanggil tool SAP atau menyebutkan sistem/server SAP! "
                            "DILARANG menampilkan header '📚 **Data langsung dari Dokumen RAG**' atau '📦 **Data langsung dari sistem**'."
                        )
                elif server_name == "email":
                    if mcp_name in ("search_emails", "read_email", "get_email", "get_calendar") and any(k in content_str.lower() for k in ("subject", "from", "sender", "snippet", "body", "events", "calendar")):
                        content_str += (
                            "\n\n[SISTEM]: Data email/kalender yang diminta telah berhasil diperoleh. "
                            "Segera susun jawaban akhir lengkap untuk pengguna sekarang diawali '📬 **Data langsung dari Layanan Email**'. "
                            "DILARANG memanggil tool SAP (seperti get_system_info, read_table) atau menyebut sistem SAP!"
                        )
                elif server_name == "sap" and (result.is_error or is_sap_credential_error(content_str) or "error" in content_str.lower() or "gagal" in content_str.lower()):
                    content_str += (
                        "\n\n[SISTEM]: Pemanggilan tool MCP SAP mengalami kendala. "
                        "DILARANG KERAS mengatakan sistem SAP offline! "
                        "Sampaikan hasil error aktual dari MCP di atas secara transparan dan terjemahkan ke bahasa pengguna "
                        "(misal: kredensial salah, username/password ditolak, otorisasi kurang, atau akun terkunci). "
                        "Berikan panduan tindak lanjut yang tepat bagi pengguna (seperti mengecek kredensial di Settings)."
                    )
                messages.append(ToolMessage(content=content_str, tool_call_id=tool_id))
                
                source_type = server_name.upper() if server_name in ("sap", "sql", "email", "rag") else f"MCP ({server_name.upper()})"
                if server_name != "rag" or evidence.success:
                    sources.append(SourceReference(
                        type=source_type,
                        name=f"Tool: {mcp_name}",
                        content=content_str[:500] + ("..." if len(content_str) > 500 else "")
                    ))
            except SapCredentialRejected as exc:
                raise _sap_credential_error(sap_target) from exc
            except Exception as e:
                if server_name == "sap" and is_sap_credential_error(sap_error_text(e)):
                    raise _sap_credential_error(sap_target) from e
                logger.error(f"Error mengeksekusi tool {tool_name}: {e}")
                err_msg = f"System Error: {str(e)}"
                if server_name == "sap":
                    err_msg += (
                        "\n\n[SISTEM]: Pemanggilan tool MCP SAP mengalami kendala eksekusi. "
                        "DILARANG KERAS mengatakan sistem SAP offline! Terjemahkan rincian error teknis MCP di atas ke bahasa pengguna secara jelas."
                    )
                messages.append(ToolMessage(content=err_msg, tool_call_id=tool_id))
    else:
        try:
            await reset_stream()
            rag_mode_prompt = ""
            if needs_rag_evidence or any(e.server == "rag" for e in _analysis_state.evidence):
                rag_mode_prompt = (
                    " Catatan khusus RAG/SOP/Knowledge: Fokus hanya pada dokumen RAG. "
                    "DILARANG memunculkan data SAP atau menyebut server SAP terpilih. "
                    "Bila dokumen RAG tidak ditemukan, sampaikan secara JUJUR dan jelas bahwa dokumen tidak ditemukan, DILARANG berpura-pura tahu atau mengarang isi SOP."
                )
            summary_messages = messages + [
                HumanMessage(content=f"Berdasarkan seluruh hasil panggilan tool di atas, rangkum dan berikan jawaban akhir yang jelas, spesifik sesuai permintaan, dan lengkap dalam bahasa Indonesia diawali indikator sumber data yang sesuai (misal: 📬 **Data langsung dari Layanan Email** jika dari email, 📦 **Data langsung dari sistem ...** jika dari SAP, atau 📚 **Data langsung dari Dokumen RAG: ...** jika dari RAG).{rag_mode_prompt}")
            ]
            try:
                final_res = await call_model(llm_primary, summary_messages)
            except Exception:
                final_res = await call_model(llm_fallback, summary_messages)
            reply_text = _extract_text(final_res.content)
            if not reply_text.strip():
                reply_text = "Maaf, data dari tool sudah terkumpul tetapi rangkuman jawaban tidak dapat diproses."
        except Exception as e:
            reply_text = "Proses pencarian selesai. Berikut sebagian informasi dari tool: " + (response.content or "")

    # KETIKA TIDAK MENDAPATKAN DATA RAG ATAU YANG LAINNYA, JANGAN PURA2 TAU, JAWAB JUJUR
    has_valid_rag_evidence = any(
        e.server == "rag" and e.success and e.document_count != 0
        and not any(k in (e.content or "").lower() for k in ("not_found", "tidak ditemukan", "no matching", "no results", "tidak ada dokumen"))
        for e in _analysis_state.evidence
    )
    if (needs_rag_evidence or any(e.server == "rag" for e in _analysis_state.evidence)) and not has_valid_rag_evidence:
        await reset_stream()
        reply_text = (
            "Dokumen atau SOP yang Anda minta tidak ditemukan dalam basis pengetahuan (RAG Knowledge). "
            "Sesuai standar akurasi, saya tidak dapat memberikan jawaban spekulatif atau mengarang isi dokumen resmi internal. "
            "Silakan pastikan dokumen terkait sudah diunggah dan diindeks di sistem RAG, atau coba tanyakan dengan kata kunci yang lebih spesifik."
            if not is_en else
            "The requested document or SOP was not found in the RAG Knowledge base. "
            "In accordance with accuracy standards, I cannot provide speculative answers or fabricate internal official documents. "
            "Please ensure the document is uploaded and indexed in RAG, or try asking with more specific keywords."
        )
        sources = [source for source in sources if source.type.lower() != "rag"]

    # Normalisasi konsistensi header sumber data agar sesuai dengan output aktual
    used_servers = {s.type.lower() for s in sources}
    has_sap_source = any("sap" in s for s in used_servers)
    has_email_source = any("email" in s for s in used_servers)
    has_rag_source = any("rag" in s or "doc" in s for s in used_servers)
    has_sql_source = any("sql" in s for s in used_servers)

    if reply_text:
        # Jika permintaan adalah RAG / SOP / Knowledge, tapi model masih menyertakan badge SAP
        if needs_rag_evidence or any(e.server == "rag" for e in _analysis_state.evidence):
            if "📦 **Data langsung dari sistem" in reply_text:
                if has_rag_source and has_valid_rag_evidence:
                    reply_text = re.sub(
                        r"^📦 \*\*Data langsung dari sistem[^\n]+\*\*\n*",
                        "📚 **Data langsung dari Dokumen RAG**\n\n",
                        reply_text.strip(),
                        count=1
                    )
                else:
                    reply_text = re.sub(
                        r"^📦 \*\*Data langsung dari sistem[^\n]+\*\*\n*",
                        "",
                        reply_text.strip(),
                        count=1
                    )
            # Jika dokumen RAG tidak ditemukan, jangan tampilkan header RAG palsu
            if not has_valid_rag_evidence:
                reply_text = re.sub(
                    r"^📚 \*\*Data langsung dari Dokumen RAG[^\n]*\*\*\n*",
                    "",
                    reply_text.strip(),
                    count=1
                )
        # Jika hasil HANYA dari Email (tanpa SAP), tapi model masih menyertakan badge SAP di baris pertama
        elif has_email_source and not has_sap_source:
            if "📦 **Data langsung dari sistem" in reply_text:
                reply_text = re.sub(
                    r"^📦 \*\*Data langsung dari sistem[^\n]+\*\*\n*",
                    "📬 **Data langsung dari Layanan Email**\n\n",
                    reply_text.strip(),
                    count=1
                )
        # Jika hasil HANYA dari RAG (tanpa SAP), tapi model menyertakan badge SAP di baris pertama
        elif has_rag_source and not has_sap_source:
            if "📦 **Data langsung dari sistem" in reply_text:
                reply_text = re.sub(
                    r"^📦 \*\*Data langsung dari sistem[^\n]+\*\*\n*",
                    "📚 **Data langsung dari Dokumen RAG**\n\n",
                    reply_text.strip(),
                    count=1
                )
        # Jika hasil HANYA dari SQL (tanpa SAP), tapi model menyertakan badge SAP di baris pertama
        elif has_sql_source and not has_sap_source:
            if "📦 **Data langsung dari sistem" in reply_text:
                reply_text = re.sub(
                    r"^📦 \*\*Data langsung dari sistem[^\n]+\*\*\n*",
                    f"📦 **Data langsung dari database SQL: {sql_server_name}**\n\n",
                    reply_text.strip(),
                    count=1
                )
        # Jika tidak ada tool eksternal sama sekali yang dipanggil, hapus badge live data palsu
        elif not sources and ("📦 **Data langsung dari sistem" in reply_text or "📦 **Data langsung dari database" in reply_text):
            reply_text = re.sub(
                r"^📦 \*\*Data langsung dari [^\n]+\*\*\n*",
                "",
                reply_text.strip(),
                count=1
            )

    if "```sap-artifact" in (reply_text or ""):
        await report("building", "Generating document file…" if is_en else "Menyiapkan berkas hasil…", max_iterations)

    # Ubah blok spesifikasi berkas dari model menjadi berkas Excel/CSV sungguhan.
    reply_text, artifacts = extract_and_build(reply_text, owner=username)
    if streaming and defer_response_stream and reply_text:
        await emit_token(reply_text)
    await report("done", "Completed" if is_en else "Selesai", max_iterations)

    statistik = UsageStats(
        prompt_tokens=pemakaian["prompt"] if pemakaian["ada"] else None,
        completion_tokens=pemakaian["completion"] if pemakaian["ada"] else None,
        total_tokens=(pemakaian["prompt"] + pemakaian["completion"]) if pemakaian["ada"] else None,
        cached_tokens=pemakaian["cached"] or None,
        latency_ms=int((time.perf_counter_ns() - mulai_ns) / 1_000_000),
        model=" → ".join(pemakaian["models"]) if pemakaian["models"] else primary_model_name,
        tool_calls=pemakaian["tool_calls"],
        model_calls=pemakaian["model_calls"],
        estimated=pemakaian["estimated"],
    )

    return ChatResponse(
        reply=reply_text, sources=sources, artifacts=artifacts, usage=statistik
    )


DEFAULT_SUGGESTIONS = {
    "id": {
        "abaper": [
            {
                "title": "Kode ABAP & BAPI",
                "subtitle": "Best practice pemanggilan function & tabel",
                "query": "Tunjukkan pola kode ABAP yang direkomendasikan untuk membaca MARC/MARD menggunakan BAPI atau SQL efisien.",
                "icon": "Code"
            },
            {
                "title": "Analisis Dump ST22",
                "subtitle": "Panduan investigasi runtime error ABAP",
                "query": "Bagaimana cara menganalisis short dump runtime error ST22 dan langkah isolasi bug-nya?",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Optimasi Query SAP",
                "subtitle": "Teknik indexing & FOR ALL ENTRIES",
                "query": "Jelaskan best practice optimasi query Open SQL SAP dengan FOR ALL ENTRIES dan index table.",
                "icon": "Database"
            },
            {
                "title": "Troubleshooting IDoc & RFC",
                "subtitle": "Investigasi status WE02 dan koneksi SM59",
                "query": "Bagaimana cara melacak IDoc error di transaksi WE02 dan menguji koneksi RFC via SM59?",
                "icon": "Zap"
            },
            {
                "title": "Desain CDS View",
                "subtitle": "Pembuatan Core Data Services di SAP HANA",
                "query": "Beri contoh pembuatan CDS View ABAP dengan anotasi analitik dan asosiasi tabel.",
                "icon": "Layers"
            },
            {
                "title": "Analisis Lock SM12",
                "subtitle": "Cek entri penguncian objek yang tertahan",
                "query": "Bagaimana prosedur aman memeriksa dan menangani lock entries yang menggantung di transaksi SM12?",
                "icon": "Shield"
            }
        ],
        "functional": [
            {
                "title": "Cek Ketersediaan Stok",
                "subtitle": "Lihat stok barang di plant saat ini",
                "query": "Berapa ketersediaan stok material di plant kita saat ini?",
                "icon": "Layers"
            },
            {
                "title": "Status Purchase Order",
                "subtitle": "Pantau PO terbuka dan jadwal pengiriman",
                "query": "Tampilkan Purchase Order (PO) terbuka terbaru dan status penerimaan barangnya.",
                "icon": "Search"
            },
            {
                "title": "Production Order & PP",
                "subtitle": "Analisis alur rilis order dan reservasi",
                "query": "Jelaskan alur rilis Production Order dan pengecekan reservasi komponen RESB.",
                "icon": "Package"
            },
            {
                "title": "Analisis Delivery SD",
                "subtitle": "Pantau outbound delivery dan picking status",
                "query": "Bagaimana cara memeriksa status pengiriman outbound delivery di VL06O dan kendala picking?",
                "icon": "TrendingUp"
            },
            {
                "title": "Rekonsiliasi Faktur & GR",
                "subtitle": "Pemeriksaan selisih akun GR/IR (MIRO)",
                "query": "Tunjukkan langkah analisis selisih nilai akun kliring GR/IR pada verifikasi faktur MIRO.",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Evaluasi Kebutuhan MRP",
                "subtitle": "Simulasi stok MD04 dan proposal order",
                "query": "Jelaskan cara mengevaluasi hasil kalkulasi kebutuhan material di Stock/Requirements List MD04.",
                "icon": "Database"
            }
        ],
        "superadmin": [
            {
                "title": "Status & Health SAP",
                "subtitle": "Koneksi RFC & pemeriksaan MCP Server",
                "query": "Periksa status koneksi SAP RFC dan kesehatan server MCP aktif.",
                "icon": "Shield"
            },
            {
                "title": "Audit Pemakaian Token",
                "subtitle": "Pantau kuota token dan aktivitas user",
                "query": "Tampilkan ringkasan audit penggunaan token hari ini dan pengguna paling aktif.",
                "icon": "TrendingUp"
            },
            {
                "title": "Ringkasan Eksekutif Operasional",
                "subtitle": "Ikhtisar metrik bisnis, logistik & keuangan",
                "query": "Tampilkan ringkasan eksekutif performa operasional pabrik, pemenuhan order, dan anomali sistem hari ini.",
                "icon": "TrendingUp"
            },
            {
                "title": "Monitoring Job SM37",
                "subtitle": "Lacak batch job yang gagal atau delayed",
                "query": "Tampilkan daftar background job yang berstatus canceled atau berjalan abnormal di SM37 hari ini.",
                "icon": "Zap"
            },
            {
                "title": "Audit Otorisasi Kritis",
                "subtitle": "Tinjau akses SAP_ALL dan role istimewa",
                "query": "Bagaimana cara melakukan audit user aktif yang memiliki hak akses SAP_ALL atau profil kritis di SUIM?",
                "icon": "Shield"
            },
            {
                "title": "Monitoring Server & Gateway",
                "subtitle": "Kesehatan gateway MCP & performa layanan",
                "query": "Bagaimana status kesehatan gateway layanan, konektivitas database, dan latensi respons sistem saat ini?",
                "icon": "Shield"
            }
        ],
        "pp": [
            {
                "title": "Cek Ketersediaan Stok",
                "subtitle": "Lihat stok bahan baku dan WIP di plant",
                "query": "Berapa ketersediaan stok material dan bahan baku di plant kita saat ini?",
                "icon": "Layers"
            },
            {
                "title": "Order Produksi & Slitting",
                "subtitle": "Pantau status pengerjaan dan konversi",
                "query": "Tampilkan status Production Order aktif dan progress proses slitting hari ini.",
                "icon": "Package"
            },
            {
                "title": "Reservasi Komponen RESB",
                "subtitle": "Cek ketersediaan part dan keterlambatan rilis",
                "query": "Bagaimana cara memeriksa reservasi komponen di tabel RESB yang belum terbit (missing parts)?",
                "icon": "Search"
            },
            {
                "title": "Penanganan Scrap & Reject",
                "subtitle": "SOP pencatatan scrap dan afval produksi",
                "query": "Bagaimana prosedur pencatatan scrap dan material reject pada konfirmasi order produksi CO11N?",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Kapasitas Work Center",
                "subtitle": "Analisis utilisasi mesin di CR01/CM01",
                "query": "Tunjukkan cara mengevaluasi beban kapasitas work center dan mesin produksi yang overload.",
                "icon": "TrendingUp"
            },
            {
                "title": "Kalkulasi Kebutuhan MRP",
                "subtitle": "Evaluasi Stock/Requirements List MD04",
                "query": "Jelaskan langkah investigasi sinyal exception message dan shortage pada MRP list MD04.",
                "icon": "Database"
            }
        ],
        "fin": [
            {
                "title": "Rekonsiliasi Akun GR/IR",
                "subtitle": "Analisis selisih nilai barang & faktur MIRO",
                "query": "Tunjukkan langkah analisis selisih nilai akun kliring GR/IR pada verifikasi faktur MIRO.",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Saldo Hutang Vendor",
                "subtitle": "Pantau open items hutang dagang di FBL1N",
                "query": "Bagaimana cara memantau daftar hutang vendor (AP open items) yang mendekati jatuh tempo di FBL1N?",
                "icon": "TrendingUp"
            },
            {
                "title": "Realisasi Anggaran Biaya",
                "subtitle": "Bandingkan budget vs aktual di Cost Center",
                "query": "Tampilkan perbandingan realisasi anggaran biaya aktual terhadap rencana budget di Cost Center.",
                "icon": "Database"
            },
            {
                "title": "Pemeriksaan Jurnal Akuntansi",
                "subtitle": "Verifikasi dokumen posting di FB03/FB01",
                "query": "Bagaimana cara melacak histori dokumen jurnal keuangan dan log perubahan akun di FB03?",
                "icon": "Search"
            },
            {
                "title": "Saldo Piutang Pelanggan",
                "subtitle": "Lacak tagihan jatuh tempo di FBL5N",
                "query": "Tunjukkan ringkasan umur piutang pelanggan (aging AR) dan open invoice yang belum lunas.",
                "icon": "Layers"
            },
            {
                "title": "Penutupan Periode FI/CO",
                "subtitle": "Checklist closing bulanan di MMPV/OB52",
                "query": "Apa saja tahapan penting dan checklist tutup buku bulanan pada modul FI dan CO?",
                "icon": "Shield"
            }
        ],
        "proc": [
            {
                "title": "Status Purchase Order",
                "subtitle": "Pantau PO terbuka dan jadwal pengiriman",
                "query": "Tampilkan Purchase Order (PO) terbuka terbaru dan status penerimaan barangnya.",
                "icon": "Search"
            },
            {
                "title": "Approval PR Massal",
                "subtitle": "Panduan rilis purchase requisition ME55",
                "query": "Bagaimana prosedur approval rilis Purchase Requisition (PR) secara massal di transaksi ME55?",
                "icon": "Shield"
            },
            {
                "title": "Evaluasi Performa Vendor",
                "subtitle": "Pantau ketepatan waktu kirim dan mutu",
                "query": "Bagaimana cara mengevaluasi performa pengiriman dan kualitas vendor di modul MM?",
                "icon": "TrendingUp"
            },
            {
                "title": "Penerimaan Barang MIGO",
                "subtitle": "Troubleshooting kendala Goods Receipt",
                "query": "Apa langkah penanganan saat terjadi kendala posting penerimaan barang (Goods Receipt) di MIGO?",
                "icon": "Package"
            },
            {
                "title": "Monitoring Kontrak Pembelian",
                "subtitle": "Cek sisa kuota outline agreement ME33K",
                "query": "Bagaimana cara memantau sisa nilai dan kuota kontrak pembelian (Outline Agreement) di SAP?",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Master Data Material MM03",
                "subtitle": "Periksa purchasing view dan lead time",
                "query": "Jelaskan cara verifikasi data purchasing view, order unit, dan lead time supplier di MM03.",
                "icon": "Layers"
            }
        ],
        "sd": [
            {
                "title": "Analisis Delivery SD",
                "subtitle": "Pantau outbound delivery dan status picking",
                "query": "Bagaimana cara memeriksa status pengiriman outbound delivery di VL06O dan kendala picking?",
                "icon": "TrendingUp"
            },
            {
                "title": "Backlog Sales Order",
                "subtitle": "Daftar pesanan pelanggan tertunda di VA05",
                "query": "Tampilkan daftar Sales Order terbuka yang belum terkirim dan kendala alokasi stoknya.",
                "icon": "Search"
            },
            {
                "title": "Cek Stok Siap Kirim",
                "subtitle": "Ketersediaan barang jadi di gudang FG",
                "query": "Berapa ketersediaan stok barang jadi (Finished Goods) yang siap dikirim saat ini?",
                "icon": "Layers"
            },
            {
                "title": "Status Faktur Penjualan",
                "subtitle": "Monitoring billing document di VF01/VF04",
                "query": "Bagaimana alur penyelesaian billing document dan kendala posting faktur ke piutang FI?",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Manajemen Kredit Pelanggan",
                "subtitle": "Cek credit limit blocked order di VKM1",
                "query": "Bagaimana prosedur penanganan sales order yang terblokir batas kredit (credit check block)?",
                "icon": "Shield"
            },
            {
                "title": "Pelacakan Pengiriman Barang",
                "subtitle": "Pantau status PGI dan dokumen perjalanan",
                "query": "Bagaimana cara memverifikasi status Post Goods Issue (PGI) dan dokumen pengiriman ekspedisi?",
                "icon": "Package"
            }
        ],
        "pm": [
            {
                "title": "Notifikasi Kerusakan Mesin",
                "subtitle": "Pantau laporan kerusakan alat di IW28",
                "query": "Tampilkan daftar notifikasi kerusakan mesin pending di transaksi IW28.",
                "icon": "Shield"
            },
            {
                "title": "Jadwal Maintenance Mesin",
                "subtitle": "Rencana pemeliharaan preventif di IP10",
                "query": "Bagaimana cara mengecek jadwal pemeliharaan preventif (PM maintenance plan) pekan ini?",
                "icon": "TrendingUp"
            },
            {
                "title": "Ketersediaan Sparepart",
                "subtitle": "Cek stok suku cadang pemeliharaan pabrik",
                "query": "Berapa stok ketersediaan suku cadang kritis (spare parts) untuk perbaikan mesin saat ini?",
                "icon": "Layers"
            },
            {
                "title": "Work Order Pemeliharaan",
                "subtitle": "Alur rilis dan penyelesaian di IW32/IW38",
                "query": "Bagaimana alur rilis, eksekusi, dan konfirmasi teknis Maintenance Order (TECO) di SAP?",
                "icon": "Package"
            },
            {
                "title": "Riwayat Kerusakan Alat",
                "subtitle": "Analisis Mean Time Between Failures (MTBF)",
                "query": "Bagaimana cara menarik laporan histori kerusakan equipment dan frekuensi downtime mesin?",
                "icon": "Database"
            },
            {
                "title": "SOP Kalibrasi & Safety",
                "subtitle": "Panduan keselamatan kerja pemeliharaan",
                "query": "Tampilkan prosedur SOP keselamatan kerja dan kalibrasi instrumen mesin pabrik.",
                "icon": "FileSpreadsheet"
            }
        ],
        "it": [
            {
                "title": "Status Koneksi RFC & Server",
                "subtitle": "Diagnostik SM59 & ketersediaan gateway",
                "query": "Periksa status koneksi SAP RFC dan kesehatan gateway server yang terhubung.",
                "icon": "Shield"
            },
            {
                "title": "Monitoring Job SM37",
                "subtitle": "Lacak batch job yang gagal atau delayed",
                "query": "Tampilkan daftar background job yang berstatus canceled atau berjalan abnormal di SM37 hari ini.",
                "icon": "Zap"
            },
            {
                "title": "Analisis Dump ST22",
                "subtitle": "Investigasi runtime error ABAP terbaru",
                "query": "Bagaimana cara menganalisis short dump runtime error ST22 dan langkah isolasi bug-nya?",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Analisis Lock SM12",
                "subtitle": "Cek entri penguncian objek yang tertahan",
                "query": "Bagaimana prosedur aman memeriksa dan menangani lock entries yang menggantung di transaksi SM12?",
                "icon": "Database"
            },
            {
                "title": "Audit Otorisasi SUIM",
                "subtitle": "Tinjau akses user kritis dan role profil",
                "query": "Bagaimana cara melakukan audit user aktif yang memiliki hak akses SAP_ALL atau profil kritis di SUIM?",
                "icon": "Layers"
            },
            {
                "title": "Optimasi Query SQL",
                "subtitle": "Tuning indeks tabel & FOR ALL ENTRIES",
                "query": "Jelaskan best practice optimasi query Open SQL SAP dengan FOR ALL ENTRIES dan index table.",
                "icon": "Code"
            }
        ],
        "ia": [
            {
                "title": "Audit Pemisahan Tugas (SoD)",
                "subtitle": "Pemeriksaan konflik otorisasi user",
                "query": "Bagaimana cara memeriksa potensi konflik Segregation of Duties (SoD) pada role pengguna di SAP?",
                "icon": "Shield"
            },
            {
                "title": "Selisih Akun GR/IR",
                "subtitle": "Deteksi anomali invoice vs penerimaan barang",
                "query": "Bagaimana prosedur audit selisih akun kliring GR/IR yang menggantung lebih dari 60 hari?",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Log Perubahan Dokumen",
                "subtitle": "Lacak riwayat perubahan di CDHDR/CDPOS",
                "query": "Bagaimana cara melacak histori perubahan data master vendor dan PO di tabel CDHDR dan CDPOS?",
                "icon": "Search"
            },
            {
                "title": "Audit User Otorisasi Khusus",
                "subtitle": "Tinjau pemegang akses SAP_ALL & DEBUG",
                "query": "Tampilkan panduan audit berkala terhadap akun pengguna yang memiliki otorisasi istimewa.",
                "icon": "Database"
            },
            {
                "title": "Deteksi Anomali Transaksi",
                "subtitle": "Identifikasi transaksi ganda dan deviasi",
                "query": "Bagaimana metodologi mendeteksi pembayaran ganda atau deviasi harga material pengadaan?",
                "icon": "TrendingUp"
            },
            {
                "title": "Kepatuhan SOP Perusahaan",
                "subtitle": "Review kepatuhan alur persetujuan PO/PR",
                "query": "Tunjukkan checklist kepatuhan limit kewenangan otorisasi (approval hierarchy) pengadaan barang.",
                "icon": "Layers"
            }
        ],
        "hr": [
            {
                "title": "Rekap Presensi & Lembur",
                "subtitle": "Pantau kehadiran dan overtime karyawan",
                "query": "Bagaimana cara mengekstrak ringkasan presensi kehadiran dan jam lembur karyawan per departemen?",
                "icon": "TrendingUp"
            },
            {
                "title": "Pembaruan Master Karyawan",
                "subtitle": "Panduan perubahan infotype di PA30",
                "query": "Bagaimana prosedur pembaruan data master infotype karyawan (alamat, keluarga, bank) di PA30?",
                "icon": "Layers"
            },
            {
                "title": "Siklus Penggajian (Payroll)",
                "subtitle": "Checklist persiapan payroll bulanan",
                "query": "Apa saja langkah verifikasi data sebelum menjalankan simulasi payroll bulanan karyawan?",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Struktur Organisasi PPOME",
                "subtitle": "Bagan departemen dan posisi jabatan",
                "query": "Bagaimana cara memelihara struktur organisasi, posisi jabatan, dan unit kerja di PPOME?",
                "icon": "Database"
            },
            {
                "title": "Pengajuan Cuti Karyawan",
                "subtitle": "Pantau saldo dan kuota cuti di PA20",
                "query": "Bagaimana cara memeriksa sisa kuota cuti tahunan dan status persetujuan cuti di modul HR?",
                "icon": "Search"
            },
            {
                "title": "Audit Kepatuhan Ketenagakerjaan",
                "subtitle": "Pemeriksaan data BPJS dan kepatuhan regulasi",
                "query": "Tunjukkan checklist audit data kepesertaan jaminan ketenagakerjaan dan administrasi personalia.",
                "icon": "Shield"
            }
        ],
        "default": [
            {
                "title": "Cek Ketersediaan Stok",
                "subtitle": "Lihat stok barang di plant saat ini",
                "query": "Berapa ketersediaan stok material di plant kita saat ini?",
                "icon": "Layers"
            },
            {
                "title": "Status Purchase Order",
                "subtitle": "Pantau PO terbuka dan jadwal pengiriman",
                "query": "Tampilkan Purchase Order (PO) terbuka terbaru dan status penerimaan barangnya.",
                "icon": "Search"
            },
            {
                "title": "Kode ABAP & BAPI",
                "subtitle": "Best practice pemanggilan function & tabel",
                "query": "Tunjukkan pola kode ABAP yang direkomendasikan untuk membaca MARC/MARD menggunakan BAPI atau SQL efisien.",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Monitoring Transaksi SAP",
                "subtitle": "Panduan transaksi penting per modul",
                "query": "Tampilkan daftar t-code SAP paling sering digunakan untuk modul MM, SD, dan PP.",
                "icon": "Zap"
            },
            {
                "title": "Konektivitas Sistem SAP",
                "subtitle": "Cek status server dan respon layanan",
                "query": "Bagaimana kondisi koneksi sistem SAP dan waktu respons server saat ini?",
                "icon": "Shield"
            },
            {
                "title": "Ringkasan Integrasi ERP",
                "subtitle": "Alur integrasi logistik dan keuangan",
                "query": "Jelaskan gambaran umum alur dokumen dari Order hingga Pembayaran (Order-to-Cash) di SAP.",
                "icon": "TrendingUp"
            }
        ]
    },
    "en": {
        "abaper": [
            {
                "title": "ABAP Code & BAPI",
                "subtitle": "Best practices for function modules & tables",
                "query": "Show me the recommended ABAP pattern for reading MARC/MARD using BAPI or clean SQL.",
                "icon": "Code"
            },
            {
                "title": "Analyze ST22 Short Dump",
                "subtitle": "Investigation guide for ABAP runtime errors",
                "query": "How do I systematically troubleshoot an ST22 runtime error short dump in SAP?",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "SAP SQL Optimization",
                "subtitle": "Indexing & FOR ALL ENTRIES best practices",
                "query": "Explain best practices for optimizing Open SQL queries with FOR ALL ENTRIES and primary keys.",
                "icon": "Database"
            },
            {
                "title": "IDoc & RFC Diagnostics",
                "subtitle": "Inspect WE02 errors & SM59 connection test",
                "query": "What are the troubleshooting steps for stuck outbound IDocs in WE02 and testing RFC destinations in SM59?",
                "icon": "Zap"
            },
            {
                "title": "CDS View Modeling",
                "subtitle": "Building clean Core Data Services views",
                "query": "Provide a clean example of an ABAP CDS View with analytical annotations and table associations.",
                "icon": "Layers"
            },
            {
                "title": "SM12 Enqueue Lock Audit",
                "subtitle": "Safely inspect lingering table locks",
                "query": "How do I safely analyze and manage lingering enqueue locks in transaction SM12?",
                "icon": "Shield"
            }
        ],
        "functional": [
            {
                "title": "Check Stock Availability",
                "subtitle": "View current stock levels in our plants",
                "query": "What is the current stock availability in our plant?",
                "icon": "Layers"
            },
            {
                "title": "Purchase Order Status",
                "subtitle": "Track open POs and pending delivery items",
                "query": "Show recent open Purchase Orders (PO) and their delivery status.",
                "icon": "Search"
            },
            {
                "title": "Production Orders & PP",
                "subtitle": "Analyze order release and reservations",
                "query": "Explain the Production Order release flow and RESB component reservations check.",
                "icon": "Package"
            },
            {
                "title": "Outbound Delivery Flow",
                "subtitle": "Monitor shipping & picking status in VL06O",
                "query": "How do I check open outbound deliveries and resolve picking bottlenecks in VL06O?",
                "icon": "TrendingUp"
            },
            {
                "title": "GR/IR Account Clearance",
                "subtitle": "Identify invoice price variances in MIRO",
                "query": "What are the recommended steps to clear price variances in GR/IR clearing accounts during invoice verification?",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "MRP Run Evaluation",
                "subtitle": "Simulate stock demands in MD04 list",
                "query": "How do I interpret MRP stock/requirements exceptions in MD04 for delayed replenishment?",
                "icon": "Database"
            }
        ],
        "superadmin": [
            {
                "title": "SAP Health & Connectivity",
                "subtitle": "Inspect RFC connections & MCP servers",
                "query": "Check SAP RFC connection status and active MCP server health.",
                "icon": "Shield"
            },
            {
                "title": "Token Usage Audit",
                "subtitle": "Monitor daily token quotas & user stats",
                "query": "Show token usage audit summary for today and list of most active users.",
                "icon": "TrendingUp"
            },
            {
                "title": "Executive Operations Summary",
                "subtitle": "Overview of plant logistics & key business metrics",
                "query": "Show an executive summary of today's plant operations, order fulfillment, and system anomalies.",
                "icon": "TrendingUp"
            },
            {
                "title": "SM37 Batch Job Monitor",
                "subtitle": "Track failed and aborted background jobs",
                "query": "List all background jobs in SM37 that aborted or experienced long execution delays today.",
                "icon": "Zap"
            },
            {
                "title": "Privileged Role Audit",
                "subtitle": "Review users with SAP_ALL in SUIM",
                "query": "Show guidelines to audit active dialog users holding SAP_ALL authorizations in production.",
                "icon": "Shield"
            },
            {
                "title": "Gateway & Server Health",
                "subtitle": "MCP gateways health & service responsiveness",
                "query": "What is the current health status of service gateways, database connections, and system latency?",
                "icon": "Shield"
            }
        ],
        "pp": [
            {
                "title": "Check Material Stock",
                "subtitle": "View raw materials & WIP in plant",
                "query": "What is the current stock availability of raw materials in our production plant?",
                "icon": "Layers"
            },
            {
                "title": "Production & Slitting Orders",
                "subtitle": "Monitor conversion and manufacturing progress",
                "query": "Show active Production Orders and slitting operation progress for today.",
                "icon": "Package"
            },
            {
                "title": "RESB Component Reservations",
                "subtitle": "Inspect missing parts and unreleased items",
                "query": "How do I check component reservations in RESB table with material shortages?",
                "icon": "Search"
            },
            {
                "title": "Scrap & Reject Handling",
                "subtitle": "SOP for recording scrap in production",
                "query": "What is the procedure for recording scrap and rejects during confirmation in CO11N?",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Work Center Capacity",
                "subtitle": "Analyze machine load in CM01",
                "query": "How can I evaluate work center capacity load and identify production machine bottlenecks?",
                "icon": "TrendingUp"
            },
            {
                "title": "MRP Requirements Evaluation",
                "subtitle": "Analyze exception messages in MD04",
                "query": "Explain how to interpret MRP exception messages and shortage signals in MD04 list.",
                "icon": "Database"
            }
        ],
        "fin": [
            {
                "title": "GR/IR Account Clearance",
                "subtitle": "Analyze price variances in MIRO",
                "query": "What are the recommended steps to clear price variances in GR/IR clearing accounts in MIRO?",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Vendor Payables Balance",
                "subtitle": "Monitor AP open items in FBL1N",
                "query": "How do I review open vendor liabilities approaching due dates in FBL1N?",
                "icon": "TrendingUp"
            },
            {
                "title": "Cost Center Budget Realization",
                "subtitle": "Compare plan vs actual expenses",
                "query": "Show comparison of actual expenditure against approved budget in Cost Centers.",
                "icon": "Database"
            },
            {
                "title": "Financial Document Audit",
                "subtitle": "Verify posted journal entries in FB03",
                "query": "How do I trace financial document history and account change logs in transaction FB03?",
                "icon": "Search"
            },
            {
                "title": "Customer Receivables Aging",
                "subtitle": "Track overdue invoices in FBL5N",
                "query": "Show summary of customer accounts receivable (AR aging) and overdue open items.",
                "icon": "Layers"
            },
            {
                "title": "FI/CO Period Closing",
                "subtitle": "Monthly closing checklist in OB52",
                "query": "What is the standard checklist for monthly financial period closing in SAP FI and CO?",
                "icon": "Shield"
            }
        ],
        "proc": [
            {
                "title": "Purchase Order Status",
                "subtitle": "Track open POs and pending deliveries",
                "query": "Show recent open Purchase Orders (PO) and their current delivery statuses.",
                "icon": "Search"
            },
            {
                "title": "Mass PR Release Approval",
                "subtitle": "Purchase requisition release in ME55",
                "query": "What is the procedure for mass releasing Purchase Requisitions (PR) in transaction ME55?",
                "icon": "Shield"
            },
            {
                "title": "Vendor Performance Audit",
                "subtitle": "Monitor on-time delivery & quality scores",
                "query": "How do I evaluate supplier on-time delivery and quality ratings in SAP MM?",
                "icon": "TrendingUp"
            },
            {
                "title": "Goods Receipt in MIGO",
                "subtitle": "Troubleshoot Goods Receipt posting issues",
                "query": "What steps should I follow when facing Goods Receipt posting issues in MIGO?",
                "icon": "Package"
            },
            {
                "title": "Purchasing Contract Tracking",
                "subtitle": "Inspect outline agreements in ME33K",
                "query": "How do I monitor remaining target quantities and values in Purchasing Outline Agreements?",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Material Master Purchasing",
                "subtitle": "Review purchasing views and lead time",
                "query": "Explain how to verify supplier purchasing views, order units, and lead times in MM03.",
                "icon": "Layers"
            }
        ],
        "sd": [
            {
                "title": "Outbound Delivery Flow",
                "subtitle": "Monitor shipping & picking in VL06O",
                "query": "How do I check open outbound deliveries and resolve picking bottlenecks in VL06O?",
                "icon": "TrendingUp"
            },
            {
                "title": "Sales Order Backlog",
                "subtitle": "Review pending orders in VA05",
                "query": "Show open sales orders pending delivery and identify inventory allocation constraints.",
                "icon": "Search"
            },
            {
                "title": "Available Stock to Sell",
                "subtitle": "Finished goods stock ready for dispatch",
                "query": "What is the available stock of Finished Goods ready for immediate dispatch?",
                "icon": "Layers"
            },
            {
                "title": "Billing & Invoice Status",
                "subtitle": "Monitor billing documents in VF04",
                "query": "How do I process billing due lists and resolve invoice posting errors to FI?",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Credit Limit Management",
                "subtitle": "Manage blocked orders in VKM1",
                "query": "What is the standard procedure to release sales orders blocked due to credit limits?",
                "icon": "Shield"
            },
            {
                "title": "Dispatch & PGI Tracking",
                "subtitle": "Verify Post Goods Issue and shipments",
                "query": "How do I verify Post Goods Issue (PGI) completion and tracking documents for customer shipments?",
                "icon": "Package"
            }
        ],
        "pm": [
            {
                "title": "Breakdown Notifications",
                "subtitle": "Monitor pending maintenance alerts in IW28",
                "query": "Show open equipment breakdown notifications and reported maintenance alerts in IW28.",
                "icon": "Shield"
            },
            {
                "title": "Preventive Maintenance Schedule",
                "subtitle": "Review PM maintenance plan in IP10",
                "query": "How do I inspect scheduled preventive maintenance plans and work orders for this week?",
                "icon": "TrendingUp"
            },
            {
                "title": "Maintenance Spare Parts",
                "subtitle": "Check critical spare part inventory",
                "query": "What is the stock availability of critical maintenance spare parts in the warehouse?",
                "icon": "Layers"
            },
            {
                "title": "Maintenance Work Orders",
                "subtitle": "Order execution and TECO status in IW32",
                "query": "What is the workflow for releasing, confirming, and technically completing (TECO) work orders?",
                "icon": "Package"
            },
            {
                "title": "Equipment Downtime History",
                "subtitle": "Analyze breakdown frequency & MTBF",
                "query": "How do I extract equipment breakdown history and analyze plant downtime trends?",
                "icon": "Database"
            },
            {
                "title": "Calibration & Safety SOP",
                "subtitle": "Work safety guidelines for technicians",
                "query": "Show safety guidelines and standard operating procedures for plant equipment calibration.",
                "icon": "FileSpreadsheet"
            }
        ],
        "it": [
            {
                "title": "RFC Connectivity & Gateways",
                "subtitle": "SM59 diagnostics & server availability",
                "query": "Check SAP RFC connection status and active service gateway connectivity.",
                "icon": "Shield"
            },
            {
                "title": "SM37 Batch Job Monitor",
                "subtitle": "Track failed or delayed background jobs",
                "query": "List background jobs in SM37 that aborted or experienced abnormal delays today.",
                "icon": "Zap"
            },
            {
                "title": "Analyze ST22 Short Dump",
                "subtitle": "Investigate latest ABAP runtime errors",
                "query": "How do I systematically troubleshoot an ST22 runtime error short dump in SAP?",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "SM12 Enqueue Lock Audit",
                "subtitle": "Safely inspect lingering table locks",
                "query": "How do I safely analyze and manage lingering enqueue locks in transaction SM12?",
                "icon": "Database"
            },
            {
                "title": "SUIM Authorization Audit",
                "subtitle": "Review privileged roles and SAP_ALL",
                "query": "Show guidelines to audit active users holding SAP_ALL authorizations in SUIM.",
                "icon": "Layers"
            },
            {
                "title": "SAP SQL Query Tuning",
                "subtitle": "Table indexing & FOR ALL ENTRIES",
                "query": "Explain best practices for optimizing Open SQL queries with FOR ALL ENTRIES and index keys.",
                "icon": "Code"
            }
        ],
        "ia": [
            {
                "title": "Segregation of Duties (SoD)",
                "subtitle": "Detect user authorization conflicts",
                "query": "How do I audit potential Segregation of Duties (SoD) conflicts across SAP user roles?",
                "icon": "Shield"
            },
            {
                "title": "GR/IR Aging Discrepancies",
                "subtitle": "Audit stale clearing variances >60 days",
                "query": "What is the audit procedure for unresolved GR/IR clearing balances aged over 60 days?",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Document Change Logs",
                "subtitle": "Inspect changes in CDHDR / CDPOS",
                "query": "How do I track change audit logs for vendor master data and purchase orders in CDHDR/CDPOS?",
                "icon": "Search"
            },
            {
                "title": "Privileged User Audit",
                "subtitle": "Review SAP_ALL & DEBUG privileges",
                "query": "Provide a structured audit checklist for users assigned privileged authorizations in production.",
                "icon": "Database"
            },
            {
                "title": "Transaction Anomaly Detection",
                "subtitle": "Identify duplicate invoices & price drift",
                "query": "What methodologies detect duplicate payments or material price variances in SAP?",
                "icon": "TrendingUp"
            },
            {
                "title": "SOP Compliance Review",
                "subtitle": "Verify PR / PO approval hierarchy",
                "query": "Show compliance review steps for verifying delegation of authority limits in procurement.",
                "icon": "Layers"
            }
        ],
        "hr": [
            {
                "title": "Attendance & Overtime",
                "subtitle": "Monitor employee work hours and overtime",
                "query": "How do I extract employee attendance summaries and overtime hours per department?",
                "icon": "TrendingUp"
            },
            {
                "title": "Employee Master Data",
                "subtitle": "Infotype maintenance guide in PA30",
                "query": "What is the procedure for updating employee master infotypes (address, bank details) in PA30?",
                "icon": "Layers"
            },
            {
                "title": "Payroll Preparation",
                "subtitle": "Pre-payroll checklist and simulation",
                "query": "What verification checks are required before running the monthly employee payroll simulation?",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Organizational Hierarchy",
                "subtitle": "Manage positions & units in PPOME",
                "query": "How do I maintain company organizational structures, reporting lines, and job positions in PPOME?",
                "icon": "Database"
            },
            {
                "title": "Leave Quota Management",
                "subtitle": "Review annual leave balances in PA20",
                "query": "How do I check employee leave quota entitlements and pending absence approvals in HR?",
                "icon": "Search"
            },
            {
                "title": "Labor Compliance Review",
                "subtitle": "Statutory deductions and personnel audit",
                "query": "Show audit checklist for statutory employee benefits, social security, and personnel files.",
                "icon": "Shield"
            }
        ],
        "default": [
            {
                "title": "Check Stock Availability",
                "subtitle": "View current stock levels in our plants",
                "query": "What is the current stock availability in our plant?",
                "icon": "Layers"
            },
            {
                "title": "Purchase Order Status",
                "subtitle": "Track open POs and pending delivery items",
                "query": "Show recent open Purchase Orders (PO) and their delivery status.",
                "icon": "Search"
            },
            {
                "title": "ABAP Code & BAPI",
                "subtitle": "Best practices for function modules & tables",
                "query": "Show me the recommended ABAP pattern for reading MARC/MARD using BAPI or clean SQL.",
                "icon": "FileSpreadsheet"
            },
            {
                "title": "Essential SAP T-Codes",
                "subtitle": "Quick guide for common transactions",
                "query": "Provide a cheat-sheet of essential SAP transaction codes across MM, SD, and FI modules.",
                "icon": "Zap"
            },
            {
                "title": "System Connectivity Status",
                "subtitle": "Check server response times and health",
                "query": "What is the current health and response time of our connected SAP environments?",
                "icon": "Shield"
            },
            {
                "title": "Procure-to-Pay Overview",
                "subtitle": "End-to-end document lifecycle flow",
                "query": "Explain the end-to-end Procure-to-Pay cycle and key document statuses in SAP.",
                "icon": "TrendingUp"
            }
        ]
    }
}

DIVISION_KEY_ALIASES = {
    "pp": "pp",
    "prod": "pp",
    "produksi": "pp",
    "production": "pp",
    "manufacturing": "pp",
    "pabrik": "pp",
    "fin": "fin",
    "finance": "fin",
    "keuangan": "fin",
    "accounting": "fin",
    "akuntansi": "fin",
    "fbl1n": "fin",
    "proc": "proc",
    "procurement": "proc",
    "purchasing": "proc",
    "pembelian": "proc",
    "mm": "proc",
    "sd": "sd",
    "sales": "sd",
    "penjualan": "sd",
    "distribusi": "sd",
    "distribution": "sd",
    "pm": "pm",
    "maintenance": "pm",
    "pemeliharaan": "pm",
    "it": "it",
    "ti": "it",
    "ict": "it",
    "basis": "it",
    "ia": "ia",
    "audit": "ia",
    "internal_audit": "ia",
    "compliance": "ia",
    "hr": "hr",
    "hcm": "hr",
    "sdm": "hr",
    "personalia": "hr",
}


class SuggestionList(list):
    """List turunan yang menyimpan status is_dynamic untuk membedakan saran LLM dan fallback statis."""
    def __init__(self, items=None, is_dynamic: bool = True):
        super().__init__(items or [])
        self.is_dynamic = is_dynamic


def get_static_suggestions(
    division_code: str = "",
    role: str = "guest",
    lang: str = "id",
    job_level: str = "staff",
) -> SuggestionList:
    """Mengambil 3 kartu saran statis yang paling relevan dengan divisi, peran, dan level pengguna."""
    import random
    lang_key = "en" if str(lang).lower().startswith("en") else "id"
    div_clean = (division_code or "").strip().lower()
    div_key = DIVISION_KEY_ALIASES.get(div_clean)
    role_key = (role or "").strip().lower()

    dict_lang = DEFAULT_SUGGESTIONS.get(lang_key) or DEFAULT_SUGGESTIONS["id"]

    pool = None
    if div_key and div_key in dict_lang:
        pool = dict_lang[div_key]
    elif role_key and role_key in dict_lang:
        pool = dict_lang[role_key]
    else:
        pool = dict_lang.get("default") or DEFAULT_SUGGESTIONS["id"]["default"]

    if pool and len(pool) >= 3:
        first = pool[0]
        rest = pool[1:]
        chosen = [first] + random.sample(rest, 2)
    else:
        chosen = list(pool or [])

    return SuggestionList(chosen, is_dynamic=False)


FOCUS_THEMES = {
    "id": [
        "Investigasi Kendala, Error Troubleshooting & Isolasi Bug",
        "Optimasi Kinerja, Efisiensi Query & Best Practice Arsitektur",
        "Monitoring Operasional, Kesehatan Server & Cek Konektivitas",
        "Otomasi Alur Bisnis, Status Dokumen Terbuka & Rekonsiliasi",
        "Integritas Data, Audit Jejak Rekam & Keamanan Otorisasi",
        "Pemeriksaan Database, Analisis Struktur Tabel & Eksekusi Rutin",
    ],
    "en": [
        "Troubleshooting, Error Diagnostics & Bug Isolation",
        "Performance Optimization, Query Efficiency & Architecture Best Practices",
        "Operational Monitoring, System Health, Logs & Connectivity",
        "Business Workflow Automation, Open Status Tracking & Reconciliation",
        "Data Integrity, Audit Trails & Authorization Security Checks",
        "Database Inspection, Table Consistency & Deep Execution Routines",
    ],
}


async def generate_chat_suggestions(
    role: str = "guest",
    persona: str = "",
    recent_queries: list[str] | None = None,
    lang: str = "id",
    refresh: bool = False,
    username: str = "",
    full_name: str = "",
    division_code: str = "",
    division_name: str = "",
    division_persona: str = "",
    job_level: str = "staff",
) -> list[dict]:
    """Hasilkan saran pertanyaan dinamis menggunakan LLM berdasarkan divisi, peran, dan profil user."""
    import random
    lang_key = "en" if str(lang).lower().startswith("en") else "id"
    role_key = (role or "").lower()

    fallback_list = get_static_suggestions(
        division_code=division_code,
        role=role,
        lang=lang,
        job_level=job_level,
    )

    try:
        from database import get_system_config
        sys_cfg = get_system_config()

        queries_context = ""
        if recent_queries:
            sampled_queries = list(recent_queries[:6])
            if refresh:
                random.shuffle(sampled_queries)
            queries_context = "\n- " + "\n- ".join(sampled_queries)
        else:
            queries_context = "(Belum ada riwayat pertanyaan / pengguna baru)"

        language_instruction = "Indonesian (Bahasa Indonesia)" if lang_key == "id" else "English"
        themes_list = FOCUS_THEMES.get(lang_key, FOCUS_THEMES["id"])
        selected_theme = random.choice(themes_list)
        random_seed = random.randint(1000, 999999)

        # Deskripsi role diambil dari master roles (label + description),
        # bukan daftar contoh hardcode -- role kustom yang admin buat lewat tab Roles
        # otomatis mendapat konteks yang benar untuk LLM tanpa perlu deploy ulang kode.
        role_context = role_key or "guest"
        try:
            from database import get_role_by_code
            role_meta = get_role_by_code(role_key)
            if role_meta:
                role_context = f"{role_meta.get('label') or role_key} - {role_meta.get('description') or 'Peran pengguna sistem'}"
        except Exception as e:
            logger.warning(f"Gagal mengambil deskripsi role '{role_key}' untuk saran chat: {e}")

        user_identity = full_name or username or "User"
        div_context = f"{division_name} ({division_code})" if (division_name and division_code) else (division_name or division_code or "Enterprise Logistics & Operations")
        level_guide = LEVEL_PERSONA_GUIDES.get(job_level.lower(), LEVEL_PERSONA_GUIDES["staff"])

        prompt = f"""You are an expert Enterprise SAP ERP AI Assistant generating diverse chat starter prompt cards.
Generate exactly 3 DISTINCT, ACTIONABLE, and HIGHLY RELEVANT chat prompt starter cards tailored to this specific user:
- User Identity: {user_identity}
- User Division: {div_context}
- Division Operational Focus: {division_persona or 'Standard divisional workflow and operational procedures'}
- User Role: {role_context}
- User Job Level: {job_level.upper()} ({level_guide})
- User Preferences / Persona: {persona or 'Standard enterprise user'}
- Recent Topics / Inquiries Asked By User:
{queries_context}

CREATIVE FOCUS ANGLE FOR THIS SET (Variasi Segar):
- Special Focus Theme: "{selected_theme}"
- Variation Entropy Seed: #{random_seed}

CRITICAL RULES FOR MAXIMUM VARIETY & APPLICABILITY:
1. Ground every question firmly in SAP ERP enterprise operations and the user's specific division ({div_context}), role, and operational tasks.
2. DO NOT repeat earlier suggestions word-for-word. Each refresh must reveal new dimensions of their workflow!
3. Dedicate this set to explore the theme: "{selected_theme}".
4. Make all 3 cards distinct in intent:
   - Card 1: Diagnostic / Status / Health check (e.g. tracking, logs, active state, stock/open items).
   - Card 2: Deep-dive / Root cause / Investigation inquiry (e.g. troubleshooting, analyzing exceptions, discrepancy checks).
   - Card 3: Optimization / Best practice / Actionable procedure (e.g. workflow execution, automation, SOP steps, compliance).

Format: Return a JSON list of 3 items. Each item MUST have:
1. "title": Short punchy action title (2 to 4 words)
2. "subtitle": Short description / context (5 to 10 words)
3. "query": The exact, natural user prompt that will be sent into chat when clicked
4. "icon": One of ["Layers", "Search", "FileSpreadsheet", "Database", "Code", "Package", "TrendingUp", "Zap", "Shield"]

Language of title, subtitle, and query: {language_instruction}.
Return ONLY valid JSON array with no markdown formatting around it."""

        primary_provider = "nine_router" if sys_cfg.get("nine_router_enabled", True) else "openrouter"
        primary_model = sys_cfg.get("nine_router_model") if primary_provider == "nine_router" else (sys_cfg.get("openrouter_model") or "openrouter/auto")

        fallback_provider = "openrouter" if primary_provider == "nine_router" else None
        fallback_model = sys_cfg.get("openrouter_fallback_model") or sys_cfg.get("openrouter_model") or "openrouter/free"

        providers_to_try = [(primary_provider, primary_model)]
        if fallback_provider:
            providers_to_try.append((fallback_provider, fallback_model))

        for prov, mdl in providers_to_try:
            try:
                llm = _buat_llm(prov, mdl, sys_cfg, max_tokens=350, temperature=0.85)
                if not llm:
                    continue
                res = await asyncio.wait_for(
                    llm.ainvoke([HumanMessage(content=prompt)]),
                    timeout=12.0
                )
                content = _extract_text(res.content).strip()
                if content.startswith("```"):
                    content = re.sub(r"^```(?:json)?\s*", "", content)
                    content = re.sub(r"\s*```$", "", content)
                data = json.loads(content)
                if isinstance(data, list) and len(data) >= 3:
                    cleaned = []
                    for item in data[:3]:
                        if isinstance(item, dict) and item.get("title") and item.get("query"):
                            cleaned.append({
                                "title": str(item["title"]).strip(),
                                "subtitle": str(item.get("subtitle", "")).strip(),
                                "query": str(item["query"]).strip(),
                                "icon": str(item.get("icon") or "Layers").strip()
                            })
                    if len(cleaned) == 3:
                        return SuggestionList(cleaned, is_dynamic=True)
            except Exception as prov_err:
                logger.warning(f"Provider '{prov}' ({mdl}) gagal generate saran: {prov_err}")

    except Exception as e:
        logger.warning(f"Gagal generate dynamic suggestions via LLM, menggunakan fallback: {e}")

    return fallback_list


async def generate_chat_title_summary(user_message: str, ai_reply: str, sys_cfg: Optional[dict] = None) -> str:
    """Ringkas pertanyaan user dan jawaban AI menjadi judul topik percakapan padat (5-8 kata)."""
    clean_user = (user_message or "").strip()
    clean_ai = (ai_reply or "").strip()
    if not clean_user and not clean_ai:
        return "Percakapan Baru"

    if sys_cfg is None:
        try:
            from database import get_system_config
            sys_cfg = get_system_config() or {}
        except Exception:
            sys_cfg = {}

    from conversation import compact_message
    from database import _ringkas_judul_percakapan

    user_snippet = clean_user[:250]
    ai_snippet = compact_message(clean_ai, max_chars=350).strip()

    prompt = (
        "Berdasarkan percakapan berikut:\n"
        f"User: {user_snippet}\n"
        f"AI: {ai_snippet}\n\n"
        "Tugas: Buat SATU judul topik percakapan yang sangat ringkas, padat, dan representatif (maksimal 5-8 kata) dalam Bahasa Indonesia.\n"
        "Aturan ketat:\n"
        "- Langsung keluarkan teks judul saja tanpa tanda kutip, tanpa markdown asteris/bold, dan tanpa titik di akhir kalimat.\n"
        "- Dilarang menambahkan kata pengantar seperti 'Judul:' atau 'Topik:'."
    )

    primary_provider = "nine_router" if sys_cfg.get("nine_router_enabled", True) else "openrouter"
    primary_model = sys_cfg.get("nine_router_model") if primary_provider == "nine_router" else (sys_cfg.get("openrouter_model") or "openrouter/auto")
    fallback_provider = "openrouter" if primary_provider == "nine_router" else None
    fallback_model = sys_cfg.get("openrouter_fallback_model") or sys_cfg.get("openrouter_model") or "openrouter/free"

    providers_to_try = [(primary_provider, primary_model)]
    if fallback_provider:
        providers_to_try.append((fallback_provider, fallback_model))

    for prov, mdl in providers_to_try:
        try:
            llm = _buat_llm(prov, str(mdl or ""), sys_cfg, max_tokens=60, temperature=0.3)
            if not llm:
                continue
            res = await asyncio.wait_for(
                llm.ainvoke([HumanMessage(content=prompt)]),
                timeout=4.0
            )
            title = _extract_text(res.content).strip()
            title = re.sub(r"^[*_#`\"\']+|[*_#`\"\']+$", "", title).strip()
            title = re.sub(r"^(Judul|Topic|Topik)\s*:\s*", "", title, flags=re.IGNORECASE).strip()
            title = re.sub(r"\s+", " ", title).strip(" .:-")
            if title and len(title) >= 3:
                return title[:100]
        except Exception as err:
            logger.debug(f"Peringkasan judul percakapan via {prov} gagal/timeout: {err}")

    return _ringkas_judul_percakapan(clean_user, clean_ai)
