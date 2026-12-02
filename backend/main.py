import asyncio
import json
import logging
import re
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Union
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse, StreamingResponse
from pydantic import BaseModel

from agent import process_chat
from artifacts import get_artifact
from uploads import MAX_ATTACHMENTS_PER_MESSAGE, UploadRejected, store_upload
from auth import (
    create_session_cookie,
    get_current_principal,
    get_current_user,
    get_current_user_optional,
    get_dashboard_access_token,
    set_dashboard_access_token,
    get_dashboard_user_id,
    set_dashboard_user_id,
    get_dashboard_session_id,
    set_dashboard_session_id,
    get_dashboard_username,
    set_dashboard_username,
)
from auth import require_superadmin as require_superadmin_token
from config import settings, _EPHEMERAL_SESSION_SECRET
from oidc_directory import fetch_directory
import database
from database import (
    add_chat_message,
    consume_guest_quota,
    attach_uploads_to_session,
    create_chat_session,
    ensure_user_exists,
    create_new_user,
    create_user_session,
    invalidate_existing_user_sessions,
    get_active_sessions_by_username,
    get_user_session,
    get_user_by_username,
    update_session_heartbeat,
    kick_user_session,
    kick_all_user_sessions,
    terminate_session_logout,
    list_active_sessions,
    record_auth_audit_log,
    list_auth_audit_logs,
    clone_role,
    create_role,
    get_role_impact,
    delete_chat_session,
    delete_role,
    delete_user_by_admin,
    get_admin_system_stats,
    get_role_codes,
    get_role_by_code,
    get_roles,
    get_top_active_users,
    get_all_sessions_for_audit,
    get_chat_messages,
    get_backend_info,
    get_chat_sessions,
    get_feedback_messages,
    get_role_limits,
    get_user_token_limit,
    get_user_token_limits,
    delete_user_token_limit,
    get_token_usage,
    hitung_permintaan_semenit,
    catat_permintaan,
    record_token_usage,
    reset_token_usage,
    ringkasan_pemakaian_harian,
    set_role_limit,
    set_user_token_limit,
    tanggal_kuota,
    truncate_chat_messages_from,
    get_system_config,
    get_user_by_username,
    init_db,
    list_all_users,
    load_upload_file,
    load_uploads,
    purge_expired_artifacts,
    purge_expired_uploads,
    rename_chat_session,
    search_chat_history,
    session_belongs_to,
    update_message_feedback,
    update_role,
    update_system_config,
    update_user_by_admin,
    update_user_full_name,
    update_user_persona,
    get_skills,
    get_skill_by_id,
    create_skill,
    update_skill,
    delete_skill,
    get_chat_modes,
    get_chat_mode_by_id,
    get_chat_mode_by_code,
    create_chat_mode,
    update_chat_mode,
    delete_chat_mode,
    set_default_chat_mode,
    get_role_modes,
    set_role_mode,
    get_modes_for_role,
    get_modes_for_user,
    get_user_modes_matrix,
    set_user_mode_override,
    get_all_user_mode_overrides,
    list_divisions,
    get_division,
    create_division,
    update_division,
    delete_division,
    get_division_impact,
)
from mcp_manager import mcp_manager
from mcp_registry import mcp_control_plane_base
from models import ChatRequest, ChatResponse, UsageStats, ScheduledTaskCreate, ScheduledTaskUpdate

logger = logging.getLogger(__name__)


async def _artifact_cleanup_loop():
    """Bersihkan berkas kedaluwarsa secara berkala selama server hidup."""
    while True:
        try:
            await asyncio.sleep(3600)
            removed = purge_expired_artifacts() + purge_expired_uploads()
            if removed:
                logger.info(f"{removed} berkas kedaluwarsa dibersihkan.")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Pembersihan berkas gagal: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Inisialisasi database schema saat server dinyalakan."""
    if _EPHEMERAL_SESSION_SECRET:
        logger.warning(
            "SESSION_SECRET tidak diset — memakai secret acak sementara. Semua sesi login "
            "akan gugur setiap restart dan tidak konsisten antar worker. "
            "Set SESSION_SECRET di .env untuk produksi."
        )
    # Kegagalan database selalu fatal: tanpa PostgreSQL aplikasi tidak punya
    # tempat menyimpan user, percakapan, maupun berkas hasil generate.
    init_db()
    # Bersihkan berkas kedaluwarsa saat startup; TTL-nya pendek sehingga tidak
    # perlu penjadwal tersendiri.
    removed = purge_expired_artifacts() + purge_expired_uploads()
    if removed:
        logger.info(f"{removed} berkas kedaluwarsa dibersihkan saat startup.")

    # Server produksi bisa berjalan berminggu-minggu tanpa restart, sehingga
    # pembersihan saat startup saja tidak cukup.
    cleanup = asyncio.create_task(_artifact_cleanup_loop())
    from scheduler import run_scheduler_loop
    scheduler_task = asyncio.create_task(run_scheduler_loop())
    try:
        yield
    finally:
        cleanup.cancel()
        scheduler_task.cancel()


app = FastAPI(title="Enterprise SAP Chat Assistant", lifespan=lifespan)

# CORS: origin dibatasi lewat CORS_ALLOW_ORIGINS. Kredensial hanya diaktifkan
# bila origin spesifik, karena "*" + credentials ditolak browser.
_origins = settings.cors_origin_list
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=_origins != ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def require_superadmin(user: dict = Depends(require_superadmin_token)) -> dict:
    """Superadmin diotorisasi oleh Dashboard OIDC BFF."""
    return user


def _mask_secret(value: str) -> str:
    """Samarkan kredensial agar tidak dikirim utuh ke browser."""
    if not value:
        return ""
    if len(value) <= 8:
        return "••••••••"
    return f"{value[:4]}••••{value[-4:]}"


def _client_ip(request: Request) -> str:
    """Alamat IP klien, menghormati X-Forwarded-For dari reverse proxy."""
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return (request.client.host if request.client else "unknown")[:64]


@app.get("/")
async def root():
    """Redirect ke halaman dokumentasi API (Swagger UI)."""
    return RedirectResponse(url="/docs")


@app.get("/healthz")
async def healthz():
    """Health check untuk load balancer / monitoring.

    Menyertakan database yang sedang dipakai; bila koneksi bermasalah endpoint
    ini melaporkan "degraded" alih-alih gagal senyap.
    """
    try:
        info = get_backend_info()
    except Exception as e:
        return {"status": "degraded", "database": "unavailable", "detail": str(e)[:200]}

    return {"status": "ok", "database": info["engine"]}


# --- AUTENTIKASI OIDC BFF ---

import httpx
import json as _json
import jwt


_jwks_clients: dict[str, jwt.PyJWKClient] = {}


def _get_jwks_client(jwks_url: str) -> jwt.PyJWKClient:
    if jwks_url not in _jwks_clients:
        _jwks_clients[jwks_url] = jwt.PyJWKClient(jwks_url, cache_jwk_set=True, lifespan=3600)
    return _jwks_clients[jwks_url]


def _dashboard_jwks_url() -> str:
    configured = getattr(settings, "dashboard_jwks_url", "")
    return configured.strip() or f"{settings.dashboard_oidc_issuer.rstrip('/')}/v1/auth/jwks"


def _allowed_redirect_hosts() -> set[str]:
    hosts = {urlparse(settings.dashboard_oidc_redirect_uri).netloc}
    hosts.update(
        host.strip()
        for host in getattr(settings, "dashboard_oidc_allowed_redirect_hosts", "").split(",")
        if host.strip()
    )
    hosts.update({"testserver", "backend:8000", "localhost:8000"})
    return {host for host in hosts if host}


def _redirect_uri_for_request(request: Request) -> str:
    host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    if host and host in _allowed_redirect_hosts() and host not in ("testserver", "backend:8000", "localhost:8000"):
        proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
        return f"{proto}://{host}/api/auth/callback"
    return settings.dashboard_oidc_redirect_uri


def _verify_oidc_id_token(id_token: str, expected_nonce: str | None) -> dict[str, Any]:
    if not id_token or not str(id_token).strip():
        raise HTTPException(status_code=400, detail="Dashboard tidak mengembalikan ID token.")

    try:
        header = jwt.get_unverified_header(id_token)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Header ID token tidak valid: {exc}") from exc

    if header.get("alg") != "RS256":
        raise HTTPException(status_code=400, detail="Algoritma ID token tidak didukung; harus RS256.")

    try:
        signing_key = _get_jwks_client(_dashboard_jwks_url()).get_signing_key_from_jwt(id_token)
    except Exception as exc:
        raise HTTPException(status_code=401, detail=f"Gagal mengambil signing key OIDC: {exc}") from exc

    try:
        claims = jwt.decode(
            id_token,
            signing_key.key,
            algorithms=["RS256"],
            issuer=settings.dashboard_oidc_issuer,
            audience=settings.dashboard_oidc_client_id,
            options={
                "verify_signature": True,
                "verify_iss": True,
                "verify_aud": True,
                "verify_exp": True,
                "require": ["exp", "iss", "aud", "sub"],
            },
        )
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(status_code=401, detail="ID token OIDC kedaluwarsa.") from exc
    except jwt.InvalidIssuerError as exc:
        raise HTTPException(status_code=401, detail="Issuer ID token OIDC tidak valid.") from exc
    except jwt.InvalidAudienceError as exc:
        raise HTTPException(status_code=401, detail="Audience ID token OIDC tidak valid.") from exc
    except Exception as exc:
        raise HTTPException(status_code=401, detail=f"ID token OIDC tidak valid: {exc}") from exc

    if expected_nonce:
        token_nonce = claims.get("nonce")
        if not token_nonce or token_nonce != expected_nonce:
            raise HTTPException(status_code=400, detail="Nonce OIDC tidak cocok.")
    return claims

def _map_dashboard_user(dash_user: dict, access_token: str) -> dict:
    """Map dashboard-mcp PublicUser to ai-assistant principal dict.

    ponytail: single-department/single-division assumption matches current
    consumers of `org_units`/`division_code`. Upgrade path: pluralize keys
    when multi-org scoping lands.
    """
    raw_depts = dash_user.get("departments") or dash_user.get("department") or []
    depts = raw_depts if isinstance(raw_depts, list) else [raw_depts]
    depts = [dept for dept in depts if isinstance(dept, dict)]
    divs = dash_user.get("divisions") or []
    poss = dash_user.get("positions") or []
    raw_role = dash_user.get("rawRole") or dash_user.get("roles") or dash_user.get("role")
    roles = [str(r.get("code") or r.get("name") or "" if isinstance(r, dict) else r).strip().lower()
             for r in ([raw_role] if isinstance(raw_role, (str, dict)) else (raw_role or [])) if r]
    roles = [r for r in roles if r]
    if not dash_user.get("id") or not dash_user.get("username") or not roles:
        raise HTTPException(status_code=502, detail="Respons identitas OIDC tidak lengkap.")
    primary = roles[0]
    first_dept = depts[0] if depts else {}
    first_div = divs[0] if divs else {}
    first_pos = poss[0] if poss else {}
    return {
        "sub": dash_user["id"],
        "username": dash_user["username"],
        "full_name": dash_user.get("displayName") or dash_user.get("display_name") or "",
        "role": primary,
        "roles": roles,
        "assistant_persona": "",  # populated lazily by ensure_user_exists
        # Status ini adalah keputusan otoritas OIDC; jangan pernah diubah oleh
        # BFF agar akun baru/reset tidak lolos ke aplikasi sebelum password baru disetel.
        "force_change_password": bool(
            dash_user.get("mustChangePassword", dash_user.get("must_change_password", False))
        ),
        "division_code": first_div.get("code"),
        "division_name": first_div.get("name"),
        "department_code": first_dept.get("code") or first_dept.get("key"),
        "department_name": first_dept.get("name") or first_dept.get("displayName"),
        "job_level": str(first_pos.get("jobLevel") or "").lower(),
        "org_units": [d.get("name") or d.get("displayName") for d in depts
                      if d.get("name") or d.get("displayName")],
        "access_token": access_token,
        "is_guest": False,
    }


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _detect_client_device(
    ua_str: str,
    req_name: Optional[str] = None,
    req_type: Optional[str] = None,
    req_os: Optional[str] = None,
    req_browser: Optional[str] = None,
):
    ua = ua_str or ""
    ua_lower = ua.lower()

    os_name = req_os
    if not os_name:
        if "iphone" in ua_lower or "ipad" in ua_lower or "ipod" in ua_lower:
            os_name = "iOS"
        elif "android" in ua_lower:
            os_name = "Android"
        elif "windows" in ua_lower:
            os_name = "Windows"
        elif "macintosh" in ua_lower or "mac os" in ua_lower:
            os_name = "macOS"
        elif "linux" in ua_lower:
            os_name = "Linux"
        else:
            os_name = "OS Web"

    device_type = req_type
    if not device_type:
        if "ipad" in ua_lower or "tablet" in ua_lower:
            device_type = "tablet"
        elif "mobi" in ua_lower or "iphone" in ua_lower or "android" in ua_lower:
            device_type = "mobile"
        else:
            device_type = "desktop"

    browser_name = req_browser
    if not browser_name:
        if "edg" in ua_lower:
            browser_name = "Edge"
        elif "chrome" in ua_lower and "chromium" not in ua_lower:
            browser_name = "Chrome"
        elif "safari" in ua_lower and "chrome" not in ua_lower:
            browser_name = "Safari"
        elif "firefox" in ua_lower:
            browser_name = "Firefox"
        elif "opera" in ua_lower or "opr" in ua_lower:
            browser_name = "Opera"
        else:
            browser_name = "Web Browser"

    device_name = req_name
    if not device_name:
        if device_type == "mobile":
            device_name = f"HP ({browser_name} - {os_name})"
        elif device_type == "tablet":
            device_name = f"Tablet ({browser_name} - {os_name})"
        else:
            device_name = f"PC ({browser_name} - {os_name})"

    terminal_info = f"{browser_name} / {os_name}"
    return device_name, device_type, os_name, browser_name, terminal_info


class LoginRequest(BaseModel):
    username: str
    password: str
    device_name: Optional[str] = None
    device_type: Optional[str] = None
    os: Optional[str] = None
    browser: Optional[str] = None




@app.post("/api/auth/login")
@app.post("/api/login")
async def auth_login(req: LoginRequest, request: Request, response: Response):
    username = (req.username or "").strip()
    password = req.password or ""
    if not username or not password:
        raise HTTPException(status_code=400, detail="Username dan password wajib diisi.")

    client_ip = _client_ip(request)
    ua_str = request.headers.get("user-agent", "")
    dev_name, dev_type, dev_os, dev_browser, term_info = _detect_client_device(
        ua_str, req.device_name, req.device_type, req.os, req.browser
    )

    base = settings.dashboard_oidc_issuer.rstrip("/")
    login_success = False
    oidc_unavailable = False
    principal = None
    access_token = None
    session_exp_sec = settings.session_expire_hours * 3600

    # 1. Coba autentikasi via Central Dashboard OIDC
    try:
        login_payload = {"username": username, "password": password}
        if settings.dashboard_oidc_client_id:
            login_payload["clientCode"] = settings.dashboard_oidc_client_id
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(f"{base}/v1/auth/login", json=login_payload)
            # Bila gagal dengan clientCode (400 atau 401), retry 1x tanpa clientCode
            if r.status_code in (400, 401) and "clientCode" in login_payload:
                logger.warning(f"Login dengan clientCode gagal ({r.status_code}); mencoba tanpa clientCode.")
                r_retry = await client.post(f"{base}/v1/auth/login", json={"username": username, "password": password})
                if r_retry.status_code == 200:
                    r = r_retry

            if r.status_code == 200:
                session = r.json()
                principal = _map_dashboard_user(session["user"], session["accessToken"])
                access_token = session["accessToken"]
                
                # Ekstraksi refresh_token dari header Set-Cookie, r.cookies, atau body
                refresh_token = None
                from http.cookies import SimpleCookie
                for hdr in r.headers.get_list("set-cookie"):
                    c = SimpleCookie()
                    try:
                        c.load(hdr)
                        for k in ("refresh_token", "refreshToken"):
                            if k in c and c[k].value:
                                refresh_token = c[k].value.strip()
                                break
                    except Exception:
                        pass
                    if refresh_token:
                        break

                if not refresh_token:
                    refresh_token = (
                        r.cookies.get("refresh_token")
                        or r.cookies.get("refreshToken")
                        or session.get("refreshToken")
                        or session.get("refresh_token")
                    )

                if refresh_token:
                    principal["refresh_token"] = refresh_token
                principal["oidc_expires_in"] = int(session.get("expiresIn") or 900)
                session_exp_sec = int(settings.session_expire_hours * 3600)
                login_success = True
            else:
                logger.warning(f"Dashboard OIDC login failed for '{username}': HTTP {r.status_code} {r.text[:200]}")
    except httpx.HTTPError as e:
        oidc_unavailable = True
        logger.warning(f"dashboard-mcp tidak dapat dijangkau saat login: {e}")

    # OIDC adalah satu-satunya sumber autentikasi. Database lokal hanya
    # menyimpan preferensi aplikasi, tidak boleh menjadi jalur bypass login.
    if oidc_unavailable:
        raise HTTPException(status_code=502, detail="Layanan autentikasi OIDC tidak dapat dijangkau. Coba lagi nanti.")

    if not login_success or not principal:
        record_auth_audit_log(
            event_type="LOGIN_FAILED",
            username=username,
            ip_address=client_ip,
            device_name=dev_name,
            device_type=dev_type,
            browser=dev_browser,
            os=dev_os,
            user_agent=ua_str,
            status="FAILED",
            details="Username atau password salah.",
        )
        raise HTTPException(status_code=401, detail="Username atau password salah.")

    if principal.get("force_change_password"):
        # Otoritas OIDC telah menerima password sementara, tetapi AI Assistant
        # tidak boleh membuat sesi aplikasi sebelum password baru ditetapkan di OIDC.
        raise HTTPException(
            status_code=403,
            detail="Akun ini wajib membuat password baru di Dashboard OIDC sebelum menggunakan Enterprise AI Assistant.",
        )

    # Durasi sesi BFF ditentukan oleh konfigurasi server (default 24 jam)
    session_exp_sec = int(settings.session_expire_hours * 3600)

    # user_sessions.username memiliki FK ke users.username. Akun OIDC yang baru
    # pertama kali masuk belum tentu sudah tersimpan di database aplikasi.
    local_user = ensure_user_exists(
        username=principal["username"],
        role=principal.get("role"),
        roles=principal.get("roles") or [],
        full_name=principal.get("full_name") or "",
    )
    if not local_user:
        raise HTTPException(status_code=503, detail="Profil pengguna gagal disiapkan. Coba lagi nanti.")
    # PostgreSQL FK bersifat case-sensitive, sedangkan pencarian user lokal tidak.
    principal["username"] = local_user["username"]

    # Multiple-sessions support:
    # 1. Cek sesi aktif milik pengguna.
    # 2. Hanya sesi lama milik BROWSER INI (dikenali dari cookie sesinya) yang dinonaktifkan (status='replaced').
    #    Kemiripan browser/OS/IP tidak dipakai untuk memutus sesi, karena PC lain dengan browser yang sama
    #    (mis. di balik NAT/proxy) akan ikut ter-logout.
    # 3. Peringatan login bersamaan (concurrent_warning) HANYA dimunculkan jika ada sesi di PERANGKAT LAIN yang benar-benar berbeda.
    session_id = str(uuid.uuid4())
    existing_sessions = get_active_sessions_by_username(username=principal["username"])

    def _is_same_device(s: dict) -> bool:
        s_browser = (s.get("browser") or "").strip().lower()
        s_os = (s.get("os") or "").strip().lower()
        s_ip = (s.get("ip_address") or "").strip()
        s_dev = (s.get("device_name") or "").strip().lower()
        cur_browser = (dev_browser or "").strip().lower()
        cur_os = (dev_os or "").strip().lower()
        cur_ip = (client_ip or "").strip()
        cur_dev = (dev_name or "").strip().lower()

        if s_browser and cur_browser and s_os and cur_os:
            if s_browser == cur_browser and s_os == cur_os:
                if s_ip == cur_ip or s_dev == cur_dev or not s_ip or s_ip in ("127.0.0.1", "localhost", "::1"):
                    return True
        if s_dev and cur_dev and s_dev == cur_dev:
            return True
        return False

    from auth import previous_session_id_from_request
    previous_session_id = previous_session_id_from_request(request, principal["username"])
    replaced_sessions = [s for s in existing_sessions if previous_session_id and str(s.get("id")) == previous_session_id]
    other_device_sessions = [s for s in existing_sessions if s not in replaced_sessions and not _is_same_device(s)]

    if replaced_sessions:
        from database import deactivate_sessions_by_ids
        deactivate_sessions_by_ids(
            [s["id"] for s in replaced_sessions],
            reason="Digantikan oleh sesi login baru di perangkat yang sama",
            status="replaced",
        )

    has_concurrent_sessions = len(other_device_sessions) > 0

    if has_concurrent_sessions:
        for old_s in other_device_sessions:
            record_auth_audit_log(
                event_type="CONCURRENT_LOGIN_DETECTED",
                username=principal["username"],
                ip_address=client_ip,
                device_name=dev_name,
                device_type=dev_type,
                browser=dev_browser,
                os=dev_os,
                status="INFO",
                details=f"Login bersamaan aktif di perangkat {dev_name} ({client_ip}). Sesi lain tetap aktif di {old_s.get('device_name')} ({old_s.get('ip_address')}).",
            )

    sess_expires_at = datetime.now(timezone.utc) + timedelta(seconds=session_exp_sec)

    create_user_session(
        session_id=session_id,
        username=principal["username"],
        device_name=dev_name,
        device_type=dev_type,
        terminal_info=term_info,
        os=dev_os,
        browser=dev_browser,
        ip_address=client_ip,
        user_agent=ua_str,
        expires_at=sess_expires_at,
    )

    record_auth_audit_log(
        event_type="LOGIN_SUCCESS",
        username=principal["username"],
        ip_address=client_ip,
        device_name=dev_name,
        device_type=dev_type,
        browser=dev_browser,
        os=dev_os,
        user_agent=ua_str,
        status="SUCCESS",
        details="Login berhasil.",
    )

    active_devices = [s.get("device_name") for s in other_device_sessions if s.get("device_name")]
    concurrent_warning_msg = (
        f"Akun Anda juga sedang aktif di {len(other_device_sessions)} perangkat lain."
        if has_concurrent_sessions else None
    )

    principal["session_id"] = session_id
    principal["session_expire_seconds"] = session_exp_sec
    principal["browser"] = dev_browser
    principal["os"] = dev_os
    principal["ip_address"] = client_ip
    principal["concurrent_login_warning"] = has_concurrent_sessions
    principal["active_sessions_count"] = len(other_device_sessions)
    principal["active_devices"] = active_devices
    principal["concurrent_warning_message"] = concurrent_warning_msg

    response.set_cookie(
        key=settings.session_cookie_name,
        value=create_session_cookie(principal),
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite=settings.session_cookie_samesite,
        max_age=session_exp_sec,
        path="/",
    )
    return {
        "status": "success",
        "access_token": access_token,
        "token_type": "bearer",
        "session_id": session_id,
        "device_name": dev_name,
        "concurrent_login_warning": has_concurrent_sessions,
        "active_sessions_count": len(other_device_sessions),
        "active_devices": active_devices,
        "warning_message": concurrent_warning_msg,
        "user": {**principal, "authenticated": True},
    }

class ChangeOidcPasswordRequest(BaseModel):
    username: str
    current_password: str
    new_password: str


@app.post("/api/auth/change-password")
async def change_oidc_password(req: ChangeOidcPasswordRequest):
    """Ganti password sementara langsung melalui otoritas OIDC tanpa membuat sesi aplikasi."""
    username = req.username.strip()
    if not username or not req.current_password or not req.new_password:
        raise HTTPException(status_code=400, detail="Username dan kedua password wajib diisi.")
    if req.current_password == req.new_password:
        raise HTTPException(status_code=400, detail="Password baru harus berbeda dari password sementara.")

    base = settings.dashboard_oidc_issuer.rstrip("/")
    login_payload = {"username": username, "password": req.current_password}
    if settings.dashboard_oidc_client_id:
        login_payload["clientCode"] = settings.dashboard_oidc_client_id
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            login = await client.post(f"{base}/v1/auth/login", json=login_payload)
            if login.status_code in (400, 401) and "clientCode" in login_payload:
                retry = await client.post(
                    f"{base}/v1/auth/login",
                    json={"username": username, "password": req.current_password},
                )
                if retry.status_code == 200:
                    login = retry
            if login.status_code != 200:
                raise HTTPException(status_code=401, detail="Username atau password sementara salah.")
            session = login.json()
            if not session.get("user", {}).get("mustChangePassword", session.get("user", {}).get("must_change_password", False)):
                raise HTTPException(status_code=403, detail="Akun ini tidak memerlukan penggantian password sementara.")
            token = session.get("accessToken")
            if not token:
                raise HTTPException(status_code=502, detail="Respons autentikasi OIDC tidak lengkap.")
            changed = await client.post(
                f"{base}/v1/auth/change-password",
                json={"currentPassword": req.current_password, "newPassword": req.new_password},
                headers={"Authorization": f"Bearer {token}"},
            )
    except httpx.HTTPError as exc:
        logger.warning("OIDC tidak dapat dijangkau saat mengganti password: %s", exc)
        raise HTTPException(status_code=502, detail="Layanan autentikasi OIDC tidak dapat dijangkau.") from exc
    if not changed.is_success:
        logger.warning("OIDC password change failed: HTTP %s", changed.status_code)
        raise HTTPException(status_code=400 if changed.status_code in (400, 409, 422) else 502,
                            detail="Password gagal diganti di OIDC.")
    return {"status": "success"}


@app.post("/api/auth/logout")
@app.post("/api/logout")
async def auth_logout(response: Response, user: dict = Depends(get_current_user_optional)):
    session_id = user.get("session_id") if user else None
    if session_id:
        terminate_session_logout(session_id)
        record_auth_audit_log(
            event_type="LOGOUT",
            username=user.get("username", ""),
            status="SUCCESS",
            details="Pengguna keluar secara sukarela (logout).",
        )
    base = settings.dashboard_oidc_issuer.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            await client.post(f"{base}/v1/auth/logout")
    except Exception as e:
        logger.warning(f"upstream logout failed (ignored): {e}")
    response.delete_cookie(settings.session_cookie_name, path="/")
    return {"status": "ok"}


@app.get("/api/auth/session")
async def auth_session(user: dict = Depends(get_current_user_optional)):
    """Kembalikan profil user dari sesi BFF (tanpa bearer/refresh token).
    Jika tidak ada sesi login valid, kembalikan profil guest (200 OK).
    """
    if user.get("is_guest"):
        return {
            "sub": "guest",
            "username": "guest",
            "role": "guest",
            "roles": ["guest"],
            "org_units": [],
            "is_guest": True,
            "authenticated": False,
        }
    profile = {
        "sub": user["sub"],
        "username": user["username"],
        "role": user.get("role"),
        "roles": user.get("roles") or [],
        "full_name": user.get("full_name") or "",
        "division_code": user.get("division_code"),
        "division_name": user.get("division_name"),
        "department_code": user.get("department_code"),
        "department_name": user.get("department_name"),
        "job_level": user.get("job_level"),
        "org_units": user.get("org_units") or [],
        "is_guest": False,
        "authenticated": True,
    }
    # Sertakan preferensi lokal bila ada.
    local = get_user_by_username(user["username"])
    if not local:
        local = get_user_by_username(user["sub"])
    if not local and not user.get("is_guest"):
        try:
            local = ensure_user_exists(
                username=user["username"],
                role=user.get("role"),
                roles=user.get("roles") or [],
            )
        except Exception:
            pass
    if local:
        profile["assistant_persona"] = local.get("assistant_persona", "")

    session_id = user.get("session_id")
    if not session_id and not user.get("is_guest") and user.get("username"):
        session_id = str(uuid.uuid4())
        sess_expires_at = datetime.now(timezone.utc) + timedelta(hours=getattr(settings, "session_expire_hours", 24))
        create_user_session(
            session_id=session_id,
            username=user["username"],
            device_name="Browser Session",
            device_type="desktop",
            terminal_info="Web Browser",
            os="Unknown",
            browser="Web Browser",
            ip_address="127.0.0.1",
            user_agent="",
            expires_at=sess_expires_at,
        )
        user["session_id"] = session_id
    if session_id:
        profile["session_id"] = session_id

    if user.get("concurrent_login_warning"):
        profile["concurrent_login_warning"] = True
        profile["active_sessions_count"] = user.get("active_sessions_count", 1)
        profile["active_devices"] = user.get("active_devices") or []
        profile["concurrent_warning_message"] = user.get("concurrent_warning_message")

    return profile


@app.get("/api/auth/me")
@app.get("/api/me")
async def get_me(user: dict = Depends(get_current_user)):
    """Kembalikan profil user terautentikasi (401 bila belum login)."""
    return await auth_session(user)


class HeartbeatRequest(BaseModel):
    current_action: Optional[str] = None
    current_path: Optional[str] = None
    is_idle: bool = False


@app.post("/api/auth/heartbeat")
async def auth_heartbeat(
    req: HeartbeatRequest,
    response: Response,
    user: dict = Depends(get_current_user),
):
    """Heartbeat berkala dari frontend untuk memperbarui aktivitas & memperpanjang masa aktif sesi (sliding session)."""
    session_id = user.get("session_id")
    if not session_id:
        return {"status": "ok", "is_active": True}
    is_active, reason = update_session_heartbeat(
        session_id=session_id,
        current_action=req.current_action,
        current_path=req.current_path,
        is_idle=req.is_idle,
    )
    if not is_active:
        raise HTTPException(
            status_code=401,
            detail={"code": "SESSION_KICKED", "reason": reason or "Sesi Anda telah dihentikan."},
        )

    # Cek apakah ada sesi lain yang baru login di perangkat berbeda (dalam 25 detik terakhir)
    other_sessions = get_active_sessions_by_username(username=user["username"], except_session_id=session_id)
    new_login_session = None
    now_utc = datetime.now(timezone.utc)
    u_browser = (user.get("browser") or "").strip().lower()
    u_os = (user.get("os") or "").strip().lower()

    filtered_other = []
    for s in other_sessions:
        s_browser = (s.get("browser") or "").strip().lower()
        s_os = (s.get("os") or "").strip().lower()
        # Jika browser dan OS sama persis dengan sesi ini, anggap browser/perangkat yang sama
        if u_browser and s_browser and u_os and s_os and u_browser == s_browser and u_os == s_os:
            continue
        filtered_other.append(s)

    for s in filtered_other:
        c_at = s.get("created_at")
        if c_at:
            if c_at.tzinfo is None:
                c_at = c_at.replace(tzinfo=timezone.utc)
            if (now_utc - c_at).total_seconds() < 25:
                new_login_session = s
                break

    # Perbarui sliding session cookie agar browser tidak pernah kehilangan sesi selama aktif
    session_exp_sec = int(getattr(settings, "session_expire_hours", 24) * 3600)
    user_copy = dict(user)
    user_copy["session_expire_seconds"] = session_exp_sec
    response.set_cookie(
        key=settings.session_cookie_name,
        value=create_session_cookie(user_copy),
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite=settings.session_cookie_samesite,
        max_age=session_exp_sec,
        path="/",
    )

    ret = {"status": "ok", "is_active": True}
    if new_login_session:
        ret["new_concurrent_login"] = True
        ret["new_device_name"] = new_login_session.get("device_name") or "Perangkat Lain"
        ret["other_sessions_count"] = len(filtered_other)
        ret["new_session_id"] = str(new_login_session.get("id"))
    return ret

# --- PER-USER SAP CREDENTIALS ---

def _sap_subject(user: dict) -> str:
    """Use the authenticated OIDC subject as the SAP credential owner."""
    subject = str((user or {}).get("sub") or "").strip()
    if not subject:
        raise HTTPException(status_code=401, detail="Subjek OIDC tidak tersedia pada sesi.")
    return subject


class UserSapCredentialRequest(BaseModel):
    target: str
    sap_user: str = ""
    sap_password: Optional[str] = None
    sap_client: Optional[str] = None
    connection_id: Optional[str] = None
    is_update: bool = False



class BindSapTokenRequest(BaseModel):
    target: str

@app.get("/api/me/sap-credentials")
async def get_my_sap_credentials(user: dict = Depends(get_current_user)):
    """Ambil daftar konfigurasi kredensial SAP milik pengguna saat ini (tanpa password plaintext)."""
    from oidc_sap_credentials import list_status, saved_credentials
    _sap_subject(user)
    return saved_credentials(await list_status(user))


@app.get("/api/me/sap-credentials/available-servers")
async def get_available_sap_servers_endpoint(user: dict = Depends(get_current_user)):
    """Mengambil target SAP OIDC dan status kredensial pengguna."""
    _sap_subject(user)
    from oidc_sap_credentials import (
        _connection_id,
        _target_names,
        list_sap_resources,
        list_status,
        list_available_targets,
        saved_credentials,
    )
    sap_subs = await list_sap_resources()
    oidc_rows = await list_status(user)
    available_targets = await list_available_targets(user)
    user_creds = saved_credentials(oidc_rows)
    saved_ids = {c["connection_id"] for c in user_creds}
    saved_targets = {c["target"].lower().strip() for c in user_creds}

    # Map nama target OIDC ke connection_id
    target_conn_map = {}
    for t in available_targets:
        cid = _connection_id(t)
        if cid:
            for name in _target_names(t):
                target_conn_map[name] = cid

    servers = []
    for srv in sap_subs:
        name = srv.get("label") or srv.get("name") or srv.get("resource_key") or ""
        sid = srv.get("sid", "")
        client = str(srv.get("client") or "")
        env = srv.get("environment", "development")
        prod_warn = bool(srv.get("is_production", False))
        aliases = srv.get("aliases") or []
        resource_key = str(srv.get("resource_key") or "")
        primary_alias = aliases[0] if aliases else (resource_key.removeprefix("sap:") or name.lower().replace(" ", "-"))
        all_names = {primary_alias.lower(), name.lower(), resource_key.lower(), *(a.lower() for a in aliases)}
        matching_row = next((row for row in oidc_rows if all_names & _target_names(row)), None)
        has_credential = bool(matching_row and _connection_id(matching_row) in saved_ids)

        # Resolusi connection_id: ambil dari matching_row jika ada, fallback ke target_conn_map dari available_targets
        conn_id = _connection_id(matching_row or {})
        if not conn_id:
            for n in all_names:
                if n in target_conn_map:
                    conn_id = target_conn_map[n]
                    break

        servers.append({
            "name": name,
            "alias": primary_alias,
            "aliases": aliases,
            "sid": sid,
            "client": client,
            "environment": env,
            "production_warning": prod_warn,
            "is_allowed": True,
            "has_credential": has_credential,
            "connection_id": conn_id,
            "resource_key": resource_key,
        })
        
    return {
        "servers": servers,
        "saved_targets": list(saved_targets),
    }


@app.post("/api/me/sap-credentials")
async def save_my_sap_credential(req: UserSapCredentialRequest, user: dict = Depends(get_current_user)):
    """Simpan kredensial SAP di Dashboard OIDC untuk target pengguna."""
    from oidc_sap_credentials import list_status, list_available_targets, resolve_connection_id, save, saved_credentials
    _sap_subject(user)
    target = (req.target or "").strip()
    sap_user = (req.sap_user or "").strip()
    if not target or not sap_user:
        raise HTTPException(status_code=400, detail="Target SAP dan Username SAP wajib diisi.")
        
    rows = await list_status(user)
    available_targets = await list_available_targets(user)
    connection_id = resolve_connection_id(rows, target, req.connection_id or "", available_targets=available_targets)
    existing = next((item for item in saved_credentials(rows) if item["connection_id"] == connection_id), None)
    if existing and not req.is_update:
        # Jika bukan update, jangan izinkan duplikasi
        raise HTTPException(
            status_code=400,
            detail=f"Kredensial untuk target SAP '{target}' sudah tersimpan. Silakan gunakan tombol Edit untuk memperbaruinya."
        )

    password = (req.sap_password or "").strip()
    if not existing and not password:
        raise HTTPException(status_code=400, detail="Password SAP wajib diisi untuk kredensial baru.")
    await save(user, connection_id, sap_user, password or None)
    return {"success": True,
            "message": f"Kredensial SAP untuk '{target}' berhasil disimpan terenkripsi."}


@app.post("/api/me/sap-credentials/test")
async def test_my_sap_credential(req: UserSapCredentialRequest, user: dict = Depends(get_current_user)):
    """Uji konektivitas live ke server SAP menggunakan endpoint test OIDC."""
    from oidc_sap_credentials import list_status, list_available_targets, resolve_connection_id, test_credential
    _sap_subject(user)
    target = (req.target or "").strip()
    sap_user = (req.sap_user or "").strip()
    password = (req.sap_password or "").strip()
    if not target or not sap_user:
        raise HTTPException(status_code=400, detail="Target SAP dan Username SAP wajib diisi untuk pengujian.")
    if not password:
        raise HTTPException(status_code=400, detail="Password SAP wajib diisi untuk menguji kredensial ke server SAP.")

    rows = await list_status(user)
    available_targets = await list_available_targets(user)
    connection_id = resolve_connection_id(rows, target, req.connection_id or "", available_targets=available_targets)

    try:
        result = await test_credential(user, connection_id, sap_user, password)
        if isinstance(result, dict) and (result.get("ok") is False or result.get("success") is False):
            msg = result.get("message") or result.get("error") or "Kredensial SAP salah atau koneksi gagal."
            raise HTTPException(status_code=400, detail=msg)
        return {
            "success": True,
            "message": (result.get("message") if isinstance(result, dict) and result.get("message") else None)
                       or f"Kredensial SAP untuk '{target}' valid dan berhasil terhubung!",
            "result": result,
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"Gagal menguji koneksi SAP ke '{target}': {exc}")
        raise HTTPException(status_code=502, detail=f"Koneksi ke SAP gagal: {str(exc)}")


@app.delete("/api/me/sap-credentials/{target}")
async def delete_my_sap_credential(target: str, user: dict = Depends(get_current_user)):
    """Hapus kredensial SAP pribadi di Dashboard OIDC."""
    from oidc_sap_credentials import delete, list_status, list_available_targets, resolve_connection_id
    from database import delete_user_sap_token
    subject = _sap_subject(user)
    target_clean = (target or "").strip()
    if not target_clean:
        raise HTTPException(status_code=400, detail="Target tidak valid.")
    rows = await list_status(user)
    available_targets = await list_available_targets(user)
    connection_id = resolve_connection_id(rows, target_clean, available_targets=available_targets)
    await delete(user, connection_id)
    delete_user_sap_token(subject, connection_id)
    return {"success": True, "message": f"Kredensial untuk '{target_clean}' telah dihapus."}


@app.post("/api/me/sap-credentials/bind-token")
async def bind_sap_token(req: BindSapTokenRequest, user: dict = Depends(get_current_user)):
    """Endpoint lama; kredensial kini disimpan dan dipakai langsung di OIDC."""
    raise HTTPException(status_code=410, detail="Gunakan SAP Login yang tersambung ke Dashboard OIDC.")


def _oidc_session_unavailable() -> HTTPException:
    # 403, bukan 401: sesi aplikasi masih sah; 401 membuat frontend me-logout pengguna.
    return HTTPException(
        status_code=403,
        detail="Sesi OIDC Central Dashboard tidak tersedia atau telah berakhir. Silakan login ulang untuk memakai fitur ini.",
    )


def _dashboard_upstream_error(r: httpx.Response) -> HTTPException:
    """Teruskan error dashboard-mcp tanpa meneruskan 401 (token OIDC) sebagai 401 sesi aplikasi."""
    if r.status_code == 401:
        return _oidc_session_unavailable()
    return HTTPException(status_code=r.status_code, detail=r.text)


class RequestMcpAccessPayload(BaseModel):
    connectionId: str
    reason: Optional[str] = None


@app.get("/api/mcp/access-requests/available")
async def get_available_mcp_access_requests(user: dict = Depends(get_current_user)):
    """Proxy to dashboard-mcp /v1/access-requests/available."""
    from auth import get_dashboard_access_token
    access_token = (user or {}).get("access_token") or (user or {}).get("dashboard_token") or get_dashboard_access_token()
    if not access_token:
        raise _oidc_session_unavailable()
    base = mcp_control_plane_base("sap")
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                f"{base}/v1/access-requests/available",
                headers={"Authorization": f"Bearer {access_token}"},
            )
    except httpx.HTTPError as e:
        logger.error(f"dashboard-mcp unreachable for access requests available: {e}")
        raise HTTPException(status_code=502, detail="Layanan otorisasi MCP tidak merespons.")
    if r.status_code != 200:
        raise _dashboard_upstream_error(r)
    return r.json()


@app.post("/api/mcp/access-requests")
async def submit_mcp_access_request(req: RequestMcpAccessPayload, user: dict = Depends(get_current_user)):
    """Proxy to dashboard-mcp POST /v1/access-requests."""
    from auth import get_dashboard_access_token
    access_token = (user or {}).get("access_token") or (user or {}).get("dashboard_token") or get_dashboard_access_token()
    if not access_token:
        raise _oidc_session_unavailable()
    base = mcp_control_plane_base("sap")
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                f"{base}/v1/access-requests",
                json={"connectionId": req.connectionId, "reason": req.reason},
                headers={"Authorization": f"Bearer {access_token}"},
            )
    except httpx.HTTPError as e:
        logger.error(f"dashboard-mcp unreachable for submitting access request: {e}")
        raise HTTPException(status_code=502, detail="Layanan otorisasi MCP tidak merespons.")
    if r.status_code != 201 and r.status_code != 200:
        raise _dashboard_upstream_error(r)
    return r.json()


@app.get("/api/mcp/access-requests/me")
async def get_my_mcp_access_requests(user: dict = Depends(get_current_user)):
    """Proxy to dashboard-mcp GET /v1/access-requests/me."""
    from auth import get_dashboard_access_token
    access_token = (user or {}).get("access_token") or (user or {}).get("dashboard_token") or get_dashboard_access_token()
    if not access_token:
        raise _oidc_session_unavailable()
    base = mcp_control_plane_base("sap")
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                f"{base}/v1/access-requests/me",
                headers={"Authorization": f"Bearer {access_token}"},
            )
    except httpx.HTTPError as e:
        logger.error(f"dashboard-mcp unreachable for access requests history: {e}")
        raise HTTPException(status_code=502, detail="Layanan otorisasi MCP tidak merespons.")
    if r.status_code != 200:
        raise _dashboard_upstream_error(r)
    return r.json()

# --- KONFIGURASI ---

class ConfigUpdate(BaseModel):
    mcp_sap_config_json: str = None
    mcp_rag_config_json: str = None
    mcp_sql_config_json: str = None
    mcp_email_config_json: str = None
    nine_router_enabled: bool = None
    nine_router_base_url: str = None
    nine_router_model: str = None
    nine_router_api_key: str = None
    local_llm_enabled: Optional[bool] = None
    local_llm_base_url: Optional[str] = None
    local_llm_model: Optional[str] = None
    local_llm_api_key: Optional[str] = None
    primary_ai_provider: Optional[str] = None
    openrouter_enabled: bool = None
    openrouter_model: str = None
    openrouter_fallback_model: str = None
    openrouter_api_key: str = None
    assistant_persona: str = ""
    full_name: str = None
    global_assistant_persona: str = None
    ai_suggestions_enabled: bool = None
    require_login: Optional[bool] = None


class CreateMcpServerRequest(BaseModel):
    id: str
    name: str
    description: Optional[str] = ""
    url: str
    transport_type: Optional[str] = "http"
    auth_token: Optional[str] = ""
    headers: Optional[dict] = None
    icon: Optional[str] = "Server"
    enabled: Optional[bool] = True


class UpdateMcpServerRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    url: Optional[str] = None
    transport_type: Optional[str] = None
    auth_token: Optional[str] = None
    headers: Optional[dict] = None
    icon: Optional[str] = None
    enabled: Optional[bool] = None


class TestMcpConnectionRequest(BaseModel):
    server_id: Optional[str] = None
    url: Optional[str] = None
    auth_token: Optional[str] = None
    headers: Optional[dict] = None
    transport_type: Optional[str] = "http"


@app.get("/api/config")
async def get_config(user: dict = Depends(get_current_user)):
    profile = get_user_by_username(user["username"])
    if not profile:
        profile = get_user_by_username(user.get("sub", ""))
    if not profile:
        try:
            profile = ensure_user_exists(
                username=user["username"],
                role=user.get("role"),
                roles=user.get("roles") or [],
            )
        except Exception:
            pass
    if not profile:
        user_role = user.get("role")
        user_roles = user.get("roles") or []
        profile = {
            "username": user["username"],
            "full_name": user.get("full_name") or "",
            "role": user_role,
            "roles": user_roles,
            "assistant_persona": "",
            "force_change_password": False,
        }

    sys_cfg = get_system_config()
    is_admin = "superadmin" in [str(r).lower() for r in user.get("roles") or []]

    payload = {
        "assistant_persona": profile["assistant_persona"],
        "full_name": user.get("full_name") or "",
        "role": user.get("role") or "",
        # Persona organisasi ditampilkan (baca-saja bagi non-admin) agar user
        # memahami dasar perilaku asisten sebelum menambah preferensi pribadi.
        "global_assistant_persona": sys_cfg.get("global_assistant_persona", ""),
    }

    # Konfigurasi sistem (termasuk endpoint internal) hanya untuk superadmin.
    if is_admin:
        sql_json = sys_cfg.get("mcp_sql_config_json", sys_cfg.get("mcp_email_config_json", ""))
        payload.update({
            "mcp_sap_config_json": sys_cfg.get("mcp_sap_config_json", ""),
            "mcp_rag_config_json": sys_cfg.get("mcp_rag_config_json", ""),
            "mcp_sql_config_json": sql_json,
            "mcp_email_config_json": sql_json,
            "nine_router_enabled": sys_cfg.get("nine_router_enabled", True),
            "nine_router_base_url": sys_cfg.get("nine_router_base_url", ""),
            "nine_router_model": sys_cfg.get("nine_router_model", ""),
            "local_llm_enabled": sys_cfg.get("local_llm_enabled", False),
            "local_llm_base_url": sys_cfg.get("local_llm_base_url", ""),
            "local_llm_model": sys_cfg.get("local_llm_model", ""),
            "local_llm_api_key": _mask_secret(sys_cfg.get("local_llm_api_key", "")),
            "local_llm_api_key_set": bool(sys_cfg.get("local_llm_api_key")),
            "primary_ai_provider": sys_cfg.get("primary_ai_provider", "nine_router"),
            "openrouter_enabled": sys_cfg.get("openrouter_enabled", False),
            "openrouter_model": sys_cfg.get("openrouter_model", ""),
            "openrouter_fallback_model": sys_cfg.get("openrouter_fallback_model", ""),
            # API key tidak pernah dikirim utuh; frontend hanya perlu tahu
            # apakah sudah terisi dan mengirim nilai baru saat diganti.
            "nine_router_api_key": _mask_secret(sys_cfg.get("nine_router_api_key", "")),
            "nine_router_api_key_set": bool(sys_cfg.get("nine_router_api_key")),
            "openrouter_api_key": _mask_secret(sys_cfg.get("openrouter_api_key", "")),
            "openrouter_api_key_set": bool(sys_cfg.get("openrouter_api_key")),
            "ai_suggestions_enabled": sys_cfg.get("ai_suggestions_enabled", True),
            "require_login": sys_cfg.get("require_login", True),
        })

    return payload


@app.post("/api/config")
async def update_config(config: ConfigUpdate, user: dict = Depends(get_current_user)):
    profile = get_user_by_username(user["username"])
    if not profile:
        profile = get_user_by_username(user.get("sub", ""))
    if not profile:
        try:
            profile = ensure_user_exists(
                username=user["username"],
                role=user.get("role", "user"),
                roles=user.get("roles") or [user.get("role", "user")],
            )
        except Exception:
            pass
    if not profile:
        raise HTTPException(status_code=404, detail="User tidak ditemukan")

    if config.assistant_persona is not None:
        update_user_persona(profile["username"], config.assistant_persona)

    if config.full_name is not None:
        update_user_full_name(profile["username"], config.full_name)

    if "superadmin" in [str(r).lower() for r in user.get("roles") or []]:
        # Nilai bertanda mask berarti field tidak diubah user — jangan timpa.
        nine_key = config.nine_router_api_key
        if nine_key and "••••" in nine_key:
            nine_key = None
        local_key = config.local_llm_api_key
        if local_key and "••••" in local_key:
            local_key = None
        open_key = config.openrouter_api_key
        if open_key and "••••" in open_key:
            open_key = None

        saved = update_system_config(
            mcp_sap_json=config.mcp_sap_config_json,
            mcp_rag_json=config.mcp_rag_config_json,
            mcp_sql_json=config.mcp_sql_config_json or config.mcp_email_config_json,
            mcp_email_json=config.mcp_sql_config_json or config.mcp_email_config_json,
            nine_router_enabled=config.nine_router_enabled,
            nine_router_base_url=config.nine_router_base_url,
            nine_router_model=config.nine_router_model,
            nine_router_api_key=nine_key,
            local_llm_enabled=config.local_llm_enabled,
            local_llm_base_url=config.local_llm_base_url,
            local_llm_model=config.local_llm_model,
            local_llm_api_key=local_key,
            primary_ai_provider=config.primary_ai_provider,
            openrouter_enabled=config.openrouter_enabled,
            openrouter_model=config.openrouter_model,
            openrouter_fallback_model=config.openrouter_fallback_model,
            openrouter_api_key=open_key,
            global_assistant_persona=config.global_assistant_persona,
            ai_suggestions_enabled=config.ai_suggestions_enabled,
            require_login=config.require_login,
        )
        if not saved:
            raise HTTPException(status_code=503, detail="Konfigurasi provider gagal disimpan. Periksa koneksi database.")

    return {"status": "success"}


# --- CHAT SESSIONS & HISTORY ENDPOINTS ---

class CreateSessionRequest(BaseModel):
    title: str = "Percakapan Baru"


class RenameSessionRequest(BaseModel):
    title: str


def _subjek_riwayat(user: dict) -> str:
    """Sub OIDC adalah pemilik otoritatif riwayat percakapan."""
    return str((user or {}).get("sub") or "").strip()


@app.get("/api/sessions")
async def get_sessions_endpoint(user: dict = Depends(get_current_user)):
    sessions = get_chat_sessions(_subjek_riwayat(user), username=user.get("username")) or []
    now = time.time()
    for sess in sessions:
        sid = sess.get("session_id") or sess.get("id")
        job = _active_chat_jobs.get(sid) if sid else None
        is_running = bool(job and job.get("running") and (now - float(job.get("started_at") or 0) <= 600))
        sess["is_running"] = is_running
    return sessions


@app.post("/api/sessions")
async def create_session_endpoint(req: CreateSessionRequest, user: dict = Depends(get_current_user)):
    session = create_chat_session(user["username"], req.title, oidc_sub=_subjek_riwayat(user))
    if not session:
        raise HTTPException(status_code=500, detail="Subjek OIDC tidak tersedia untuk membuat sesi percakapan.")
    return session


@app.patch("/api/sessions/{session_id}")
@app.put("/api/sessions/{session_id}")
async def rename_session_endpoint(session_id: str, req: RenameSessionRequest, user: dict = Depends(get_current_user)):
    title_clean = (req.title or "").strip()
    if not title_clean:
        raise HTTPException(status_code=400, detail="Judul sesi tidak boleh kosong.")
    success = rename_chat_session(session_id, _subjek_riwayat(user), title_clean[:100])
    if not success:
        raise HTTPException(status_code=404, detail="Sesi tidak ditemukan atau bukan milik Anda.")
    return {"status": "success", "session_id": session_id, "title": title_clean[:100]}


@app.delete("/api/sessions/{session_id}")
async def delete_session_endpoint(session_id: str, user: dict = Depends(get_current_user)):
    success = delete_chat_session(session_id, _subjek_riwayat(user))
    if not success:
        raise HTTPException(status_code=404, detail="Sesi tidak ditemukan.")
    return {"status": "success"}


@app.get("/api/sessions/search")
async def search_sessions_endpoint(q: str = "", user: dict = Depends(get_current_user)):
    """Cari kata kunci hanya di riwayat subjek OIDC yang sedang login."""
    return search_chat_history(_subjek_riwayat(user), q)


@app.delete("/api/messages/{message_id}")
async def truncate_from_message_endpoint(message_id: int, user: dict = Depends(get_current_user)):
    session_id = truncate_chat_messages_from(message_id, _subjek_riwayat(user))
    if not session_id:
        raise HTTPException(status_code=404, detail="Pesan tidak ditemukan.")
    return {"session_id": session_id}


@app.get("/api/sessions/{session_id}/messages")
async def get_session_messages_endpoint(session_id: str, limit: int = 200, before_id: int = None, user: dict = Depends(get_current_user)):
    if not session_id or session_id == "undefined":
        return []
    return get_chat_messages(session_id, oidc_sub=_subjek_riwayat(user), limit=limit, before_id=before_id)


@app.get("/api/mcp/servers")
async def get_mcp_servers(user: dict = Depends(get_current_user_optional)):
    """Daftar & status live server MCP yang terkonfigurasi.
    
    Bila kontrol akses aktif, sub-servers disaring khusus untuk server yang diizinkan bagi pengguna saat ini.
    """
    raw = await mcp_manager.check_servers_status()
    return raw


# --- SUPER ADMIN ENDPOINTS ---

@app.get("/api/admin/stats")
async def get_admin_stats_endpoint(
    period: str = "month",
    limit: int = 10,
    admin: dict = Depends(require_superadmin)
):
    """Mengambil metrik statistik sistem & status live MCP servers."""
    stats = get_admin_system_stats(period=period, top_users_limit=limit)
    stats["as_of"] = datetime.now(timezone.utc).isoformat()

    # OIDC is the only source of user identity and labels.
    directory_users = await fetch_directory("users", admin.get("dashboard_token"))
    stats["total_users"] = len(directory_users)
    users_by_sub = {str(u.get("id")): u for u in directory_users if u.get("id")}
    top_users = []
    for item in stats.get("top_users", []):
        matched = users_by_sub.get(str(item.get("oidc_sub") or ""))
        if matched:
            item["username"] = matched.get("username") or ""
            item["full_name"] = matched.get("full_name") or ""
            item["role"] = matched.get("role") or ""
            top_users.append(item)
    stats["top_users"] = top_users

    mcp_st = await mcp_manager.check_servers_status()
    stats["mcp_status"] = mcp_st
    stats["mcp_servers"] = database.list_mcp_servers()
    return stats


@app.get("/api/admin/top-users")
async def get_admin_top_users_endpoint(
    period: str = "month",
    limit: int = 10,
    admin: dict = Depends(require_superadmin)
):
    """Mengambil daftar user teraktif berdasarkan filter periode tanpa reload MCP."""
    top_users = get_top_active_users(period=period, limit=limit)
    directory_users = await fetch_directory("users", admin.get("dashboard_token"))
    users_by_sub = {str(u.get("id")): u for u in directory_users if u.get("id")}
    result = []
    for item in top_users:
        matched = users_by_sub.get(str(item.get("oidc_sub") or ""))
        if matched:
            item["username"] = matched.get("username") or ""
            item["full_name"] = matched.get("full_name") or ""
            item["role"] = matched.get("role") or ""
            result.append(item)
    return result


# --- ADMIN SESSION MONITOR & SECURITY LOGS ---

@app.get("/api/admin/user-sessions")
async def get_admin_user_sessions_endpoint(
    status: str = "active",
    q: Optional[str] = None,
    admin: dict = Depends(require_superadmin),
):
    """Mengambil daftar sesi aktif dan metrik telemetri pengguna dengan identitas OIDC."""
    # Sesi dan perangkat berasal dari telemetri aplikasi; identitas pengguna
    # selalu diambil dari direktori OIDC, tidak dari tabel profil lokal.
    data = list_active_sessions(status_filter=status, search=None)
    for sess in data.get("sessions", []):
        sess["full_name"] = None
        sess["role"] = None
        sess["roles"] = []
        sess["division_name"] = None
        sess["oidc_sub"] = None
        sess["identity_source"] = "oidc_unavailable"
    try:
        directory_users = await fetch_directory("users", admin.get("dashboard_token"))
        users_by_uname = {
            str(u.get("username") or "").strip().lower(): u
            for u in directory_users
            if u.get("username")
        }
        users_by_sub = {
            str(u.get("id")): u
            for u in directory_users
            if u.get("id")
        }
        valid_sessions = []
        for sess in data.get("sessions", []):
            u_key = str(sess.get("username") or "").strip().lower()
            matched = users_by_sub.get(str(sess.get("oidc_sub") or "")) or users_by_uname.get(u_key)
            if matched:
                sess["username"] = matched.get("username") or sess.get("username")
                sess["full_name"] = matched.get("full_name") or None
                sess["role"] = matched.get("role") or None
                sess["roles"] = matched.get("roles") or []
                sess["division_name"] = matched.get("division_name") or matched.get("division_code") or None
                sess["oidc_sub"] = matched.get("id")
                sess["identity_source"] = "oidc"
                valid_sessions.append(sess)
        data["sessions"] = valid_sessions

        # Sinkronkan summary count berdasarkan sesi OIDC yang valid
        now_dt = datetime.now(timezone.utc)
        active_valid = [s for s in valid_sessions if s.get("is_active")]
        data["summary"]["total_active"] = len(active_valid)
        data["summary"]["online_now"] = sum(1 for s in active_valid if s.get("is_online"))
        data["summary"]["desktop_count"] = sum(1 for s in active_valid if s.get("device_type") == "desktop")
        data["summary"]["mobile_count"] = sum(1 for s in active_valid if s.get("device_type") == "mobile")
    except Exception as exc:
        logger.warning(f"Gagal memperkaya identitas user-sessions dengan OIDC directory: {exc}")
    if q and q.strip():
        term = q.strip().lower()
        data["sessions"] = [
            sess for sess in data.get("sessions", [])
            if any(term in str(sess.get(field) or "").lower() for field in (
                "username", "full_name", "device_name", "ip_address"
            ))
        ]
    return data


class AdminKickSessionRequest(BaseModel):
    reason: Optional[str] = None


@app.post("/api/admin/user-sessions/{session_id}/kick")
async def admin_kick_session_endpoint(
    session_id: str,
    req: Optional[AdminKickSessionRequest] = None,
    admin: dict = Depends(require_superadmin),
):
    """Admin memutuskan sesi pengguna tertentu secara paksa."""
    reason = req.reason if req else None
    success = kick_user_session(session_id, admin["username"], reason=reason)
    if not success:
        raise HTTPException(status_code=404, detail="Sesi tidak ditemukan atau sudah tidak aktif.")
    return {"status": "success", "message": "Sesi berhasil diputuskan."}


@app.post("/api/admin/users/{username}/kick-sessions")
async def admin_kick_user_sessions_endpoint(
    username: str,
    req: Optional[AdminKickSessionRequest] = None,
    admin: dict = Depends(require_superadmin),
):
    """Admin memutuskan semua sesi aktif pengguna tertentu."""
    reason = req.reason if req else None
    kicked_count = kick_all_user_sessions(username, admin["username"], reason=reason)
    return {
        "status": "success",
        "kicked_count": kicked_count,
        "message": f"{kicked_count} sesi aktif berhasil diputuskan.",
    }


@app.get("/api/admin/security-logs")
async def get_admin_security_logs_endpoint(
    username: Optional[str] = None,
    event_type: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    admin: dict = Depends(require_superadmin),
):
    """Mengambil riwayat log audit autentikasi sistem dengan identitas OIDC."""
    data = list_auth_audit_logs(
        username=username, event_type=event_type, limit=limit, offset=offset
    )
    try:
        directory_users = await fetch_directory("users", admin.get("dashboard_token"))
        users_by_uname = {
            str(u.get("username") or "").strip().lower(): u
            for u in directory_users
            if u.get("username")
        }
        for item in data.get("logs", []):
            u_key = str(item.get("username") or "").strip().lower()
            matched = users_by_uname.get(u_key)
            if matched and matched.get("full_name"):
                item["full_name"] = matched["full_name"]
    except Exception as exc:
        logger.warning(f"Gagal memperkaya identitas security-logs dengan OIDC directory: {exc}")
    return data


# --- PERAN ---
#
# 'user' lama berisi para pengembang ABAP, jadi seluruhnya dipindahkan ke
# 'abaper' oleh migrasi 0004. 'functional' dan 'user' adalah peran baru yang
# TIDAK berhak mengubah program.
# --- KUOTA TOKEN ---

DEFAULT_PENDING_DAILY_TOKEN_LIMIT = 1_000_000
DEFAULT_PENDING_BURST_TOKEN_LIMIT = 60_000

class BatasPenggunaRequest(BaseModel):
    oidc_sub: Optional[str] = None
    daily_token_limit: Optional[int] = 0     # 0 = tanpa batas
    per_minute_limit: Optional[int] = 0      # 0 = tanpa batas
    limits: Optional[Dict[str, Dict[str, Any]]] = None


def _subject_kuota(user: dict) -> str:
    """Subjek stabil untuk seluruh penyimpanan dan penegakan kuota."""
    return str((user or {}).get("sub") or "").strip()


class SaklarLimitRequest(BaseModel):
    enabled: bool


@app.get("/api/quota")
async def quota_saya_endpoint(user: dict = Depends(get_current_user)):
    """Sisa kuota pengguna yang sedang login."""
    username = user.get("username") or user.get("sub", "")
    oidc_sub = _subject_kuota(user)
    profil = get_user_by_username(username)
    if not profil:
        profil = get_user_by_username(user.get("sub", ""))
    if not profil:
        try:
            profil = ensure_user_exists(
                username=username,
                role=user.get("role", "user"),
                roles=user.get("roles") or [user.get("role", "user")],
            )
        except Exception:
            pass
    user_roles = (profil.get("roles") if profil else None) or user.get("roles") or [user.get("role", "user")]
    return status_kuota(oidc_sub, user_roles)


@app.get("/api/admin/quota")
async def quota_admin_endpoint(
    tanggal: str = None,
    admin: dict = Depends(require_superadmin),
):
    """Pengaturan batas, status saklar, dan pemakaian seluruh pengguna hari ini."""
    cfg = get_system_config()
    usage = ringkasan_pemakaian_harian(tanggal)
    directory_users = await fetch_directory("users", admin.get("dashboard_token"))
    labels_by_sub = {str(item.get("id") or "").strip(): item for item in directory_users if item.get("id")}
    for row in usage:
        directory_user = labels_by_sub.get(str(row.get("oidc_sub") or ""), {})
        row["username"] = directory_user.get("username") or row["oidc_sub"]
        row["full_name"] = directory_user.get("full_name") or ""
        row["role"] = directory_user.get("role") or "-"
    user_limits = get_user_token_limits()

    # Bersihkan limit pengguna lokal yang sudah dihapus / tidak ada di OIDC directory
    if directory_users:
        active_subs = set(labels_by_sub.keys())
        for sub in list(user_limits.keys()):
            if sub not in active_subs:
                delete_user_token_limit(sub)
                user_limits.pop(sub, None)

    # Sematkan username & full_name resmi dari OIDC pada setiap limit terkonfigurasi
    for sub, lim in user_limits.items():
        dir_u = labels_by_sub.get(sub, {})
        lim["username"] = dir_u.get("username") or sub
        lim["full_name"] = dir_u.get("full_name") or ""

    pending_limit_users = [
        {
            "id": str(directory_user.get("id") or "").strip(),
            "username": directory_user.get("username") or "",
            "full_name": directory_user.get("full_name") or "",
        }
        for directory_user in directory_users
        if str(directory_user.get("id") or "").strip()
        and str(directory_user.get("id") or "").strip() not in user_limits
    ]
    return {
        "enforced": bool(cfg.get("token_limit_enabled")),
        "usage_date": tanggal or tanggal_kuota(),
        "user_limits": user_limits,
        "pending_limit_users": pending_limit_users,
        "pending_default_daily_token_limit": DEFAULT_PENDING_DAILY_TOKEN_LIMIT,
        "pending_default_per_minute_limit": DEFAULT_PENDING_BURST_TOKEN_LIMIT,
        "usage": usage,
    }


@app.post("/api/admin/quota/enabled")
async def saklar_limit_endpoint(
    req: SaklarLimitRequest,
    admin: dict = Depends(require_superadmin),
):
    """Nyalakan atau matikan penegakan batas.

    Dimatikan bukan berarti berhenti mencatat: pemakaian tetap dihitung supaya
    admin punya angka sebelum memutuskan batas yang wajar.
    """
    update_system_config(token_limit_enabled=req.enabled)
    return {"enforced": req.enabled}


@app.put("/api/admin/quota/limits")
async def atur_batas_pengguna_endpoint(
    req: BatasPenggunaRequest,
    admin: dict = Depends(require_superadmin),
):
    """Ubah batas harian dan batas per menit untuk pengguna OIDC atau batch."""
    if req.limits:
        for oidc_sub, vals in req.limits.items():
            clean_sub = str(oidc_sub).strip()
            if not clean_sub:
                raise HTTPException(status_code=400, detail="Sub OIDC wajib diisi.")
            daily = vals.get("daily_token_limit", 0) if isinstance(vals, dict) else 0
            minute = vals.get("per_minute_limit", 0) if isinstance(vals, dict) else 0
            if not isinstance(daily, int) or not isinstance(minute, int) or daily < 0 or minute < 0:
                raise HTTPException(status_code=400, detail="Batas tidak boleh negatif.")
            if not set_user_token_limit(clean_sub, daily, minute):
                raise HTTPException(status_code=500, detail=f"Batas untuk sub OIDC gagal disimpan.")
        return {"status": "success", "user_limits": get_user_token_limits()}

    if not req.oidc_sub:
        raise HTTPException(status_code=400, detail="Sub OIDC atau daftar batas harus disertakan.")
    daily = req.daily_token_limit if req.daily_token_limit is not None else 0
    minute = req.per_minute_limit if req.per_minute_limit is not None else 0
    if daily < 0 or minute < 0:
        raise HTTPException(status_code=400, detail="Batas tidak boleh negatif.")
    if not set_user_token_limit(req.oidc_sub.strip(), daily, minute):
        raise HTTPException(status_code=500, detail="Batas gagal disimpan.")
    return {"status": "success", "user_limits": get_user_token_limits()}

@app.post("/api/admin/quota/reset")
async def reset_kuota_endpoint(
    oidc_sub: str = None,
    admin: dict = Depends(require_superadmin),
):
    """Nolkan pemakaian hari ini untuk satu subjek OIDC atau seluruh pengguna."""
    clean_sub = str(oidc_sub).strip() if oidc_sub else None
    jumlah = reset_token_usage(clean_sub)
    return {
        "status": "success",
        "direset": clean_sub or "semua pengguna",
        "baris_terhapus": jumlah,
    }


@app.get("/api/admin/feedback")
async def get_admin_feedback_endpoint(
    kind: str = "dislike",
    limit: int = 50,
    offset: int = 0,
    admin: dict = Depends(require_superadmin),
):
    """Jawaban yang dinilai pengguna, beserta pertanyaan yang memicunya.

    Angka kepuasan pada /api/admin/stats tidak dapat ditindaklanjuti tanpa daftar
    ini: perbaikan persona dan skill berangkat dari isi jawaban yang di-👎.
    """
    return get_feedback_messages(kind=kind, limit=limit, offset=offset)


@app.get("/api/admin/users")
async def get_admin_users_endpoint(admin: dict = Depends(require_superadmin)):
    """Daftar pengguna dari OIDC; tabel pengguna lokal bukan sumber identitas."""
    return await fetch_directory("users", admin.get("dashboard_token"))


class AdminCreateUserRequest(BaseModel):
    username: str
    password: Optional[str] = None
    full_name: str = ""
    role: str = "user"
    roles: Optional[List[str]] = None
    assistant_persona: str = ""
    division_code: Optional[str] = None
    job_level: Optional[str] = "staff"
    force_change_password: bool = True


@app.post("/api/admin/users")
async def create_user_endpoint(
    req: AdminCreateUserRequest,
    admin: dict = Depends(require_superadmin),
):
    raise HTTPException(status_code=405, detail="Identity master is managed by OIDC and is read-only here.")
    """Membuat profil user baru (oleh Super Admin)."""
    if not req.username:
        raise HTTPException(status_code=400, detail="Username wajib diisi.")

    clean_roles = req.roles if req.roles else ([req.role] if req.role else ["user"])
    available_roles = get_available_roles(enabled_only=True)
    for r in clean_roles:
        if r.lower() not in available_roles:
            raise HTTPException(status_code=400, detail=f"Role '{r}' tidak dikenal atau tidak aktif.")
    primary_role = "superadmin" if "superadmin" in [r.lower() for r in clean_roles] else clean_roles[0]

    res = create_new_user(
        username=req.username.strip(),
        password=req.password,
        role=primary_role,
        persona=req.assistant_persona,
        full_name=req.full_name,
        roles=clean_roles,
        force_change_password=req.force_change_password,
        division_code=req.division_code,
        job_level=req.job_level or "staff",
    )
    if not res["success"]:
        raise HTTPException(status_code=400, detail=res["message"])
    return res




class AdminUpdateUserRequest(BaseModel):
    role: Optional[str] = None
    roles: Optional[List[str]] = None
    assistant_persona: Optional[str] = None
    full_name: Optional[str] = None
    division_code: Optional[str] = None
    job_level: Optional[str] = None


@app.put("/api/admin/users/{username}")
async def update_user_endpoint(
    username: str,
    req: AdminUpdateUserRequest,
    admin: dict = Depends(require_superadmin),
):
    raise HTTPException(status_code=405, detail="Identity master is managed by OIDC and is read-only here.")
    """Memperbarui user (role, persona, divisi, atau reset password)."""
    available_roles = get_available_roles(enabled_only=True)
    clean_roles = None
    if req.roles is not None:
        clean_roles = req.roles
        for r in clean_roles:
            if r.lower() not in available_roles:
                raise HTTPException(status_code=400, detail=f"Role '{r}' tidak dikenal atau tidak aktif.")
        if admin["username"].lower() == username.lower() and "superadmin" not in [r.lower() for r in clean_roles]:
            raise HTTPException(
                status_code=400,
                detail="Anda tidak dapat menurunkan role akun superadmin yang sedang Anda gunakan.",
            )
    elif req.role:
        if req.role.lower() not in available_roles:
            raise HTTPException(status_code=400, detail="Role tidak dikenal atau tidak aktif.")
        if admin["username"].lower() == username.lower() and req.role != "superadmin":
            raise HTTPException(
                status_code=400,
                detail="Anda tidak dapat menurunkan role akun superadmin yang sedang Anda gunakan.",
            )


    res = update_user_by_admin(
        username=username,
        role=req.role,
        persona=req.assistant_persona,
        full_name=req.full_name,
        roles=clean_roles,
        division_code=req.division_code,
        update_division=(req.division_code is not None),
        job_level=req.job_level,
        update_job_level=(req.job_level is not None),
    )
    if not res["success"]:
        raise HTTPException(status_code=400, detail=res["message"])
    return res



@app.delete("/api/admin/users/{username}")
async def delete_user_endpoint(username: str, admin: dict = Depends(require_superadmin)):
    raise HTTPException(status_code=405, detail="Identity master is managed by OIDC and is read-only here.")
    """Menghapus user tertentu."""
    if admin["username"].lower() == username.lower():
        raise HTTPException(status_code=400, detail="Tidak dapat menghapus akun Anda sendiri.")

    res = delete_user_by_admin(username)
    if not res["success"]:
        raise HTTPException(status_code=400, detail=res["message"])
    return res


# --- MASTER DATA DIVISIONS ENDPOINTS ---

class AdminCreateDivisionRequest(BaseModel):
    code: str
    name: str
    description: str = ""
    persona: str = ""
    rag_allowed_tags: str = ""
    enabled: bool = True
    sort_order: int = 100


class AdminUpdateDivisionRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    persona: Optional[str] = None
    rag_allowed_tags: Optional[str] = None
    enabled: Optional[bool] = None
    sort_order: Optional[int] = None


@app.get("/api/divisions")
async def get_active_divisions_endpoint(user: dict = Depends(get_current_user)):
    """Mengambil daftar divisi aktif untuk pilihan dropdown pengguna/antarmuka."""
    return await fetch_directory("divisions", user.get("dashboard_token"))


@app.get("/api/admin/divisions")
async def get_admin_divisions_endpoint(admin: dict = Depends(require_superadmin)):
    """Daftar divisi dari OIDC (baca saja)."""
    return await fetch_directory("divisions", admin.get("dashboard_token"))


@app.post("/api/admin/divisions")
async def create_admin_division_endpoint(
    req: AdminCreateDivisionRequest,
    admin: dict = Depends(require_superadmin),
):
    raise HTTPException(status_code=405, detail="Identity master is managed by OIDC and is read-only here.")
    """Membuat divisi baru."""
    if not req.code or not req.code.strip():
        raise HTTPException(status_code=400, detail="Kode divisi wajib diisi.")
    if not req.name or not req.name.strip():
        raise HTTPException(status_code=400, detail="Nama divisi wajib diisi.")

    res = create_division(
        code=req.code.strip(),
        name=req.name.strip(),
        description=req.description or "",
        persona=req.persona or "",
        rag_allowed_tags=req.rag_allowed_tags or "",
        enabled=req.enabled,
        sort_order=req.sort_order,
    )
    if not res["success"]:
        raise HTTPException(status_code=400, detail=res["message"])
    return res


@app.put("/api/admin/divisions/{code}")
async def update_admin_division_endpoint(
    code: str,
    req: AdminUpdateDivisionRequest,
    admin: dict = Depends(require_superadmin),
):
    raise HTTPException(status_code=405, detail="Identity master is managed by OIDC and is read-only here.")
    """Memperbarui divisi yang sudah ada."""
    res = update_division(
        code=code,
        name=req.name,
        description=req.description,
        persona=req.persona,
        rag_allowed_tags=req.rag_allowed_tags,
        enabled=req.enabled,
        sort_order=req.sort_order,
    )
    if not res["success"]:
        raise HTTPException(status_code=400, detail=res["message"])
    return res


@app.get("/api/admin/divisions/{code}/impact")
async def get_admin_division_impact_endpoint(
    code: str,
    admin: dict = Depends(require_superadmin),
):
    """Mengecek dampak penghapusan divisi (jumlah user yang terhubung)."""
    return get_division_impact(code)


@app.delete("/api/admin/divisions/{code}")
async def delete_admin_division_endpoint(
    code: str,
    admin: dict = Depends(require_superadmin),
):
    raise HTTPException(status_code=405, detail="Identity master is managed by OIDC and is read-only here.")
    """Menghapus divisi (melepas asosiasi divisi dari user secara aman)."""
    res = delete_division(code)
    if not res["success"]:
        raise HTTPException(status_code=400, detail=res["message"])
    return res


# --- MASTER DATA ROLES (DINAMISASI PERAN) ---

class AdminCreateRoleRequest(BaseModel):
    code: str
    label: str
    description: Optional[str] = ""
    color: Optional[str] = "zinc"
    icon: Optional[str] = "users"
    can_modify_program: Optional[bool] = False
    enabled: Optional[bool] = True
    sort_order: Optional[int] = 100
    daily_token_limit: Optional[int] = 100000
    per_minute_limit: Optional[int] = None
    requests_per_minute: Optional[int] = None


class AdminUpdateRoleRequest(BaseModel):
    label: Optional[str] = None
    description: Optional[str] = None
    color: Optional[str] = None
    icon: Optional[str] = None
    can_modify_program: Optional[bool] = None
    enabled: Optional[bool] = None
    suspended: Optional[bool] = None
    sort_order: Optional[int] = None


@app.get("/api/admin/roles")
async def get_admin_roles_endpoint(admin: dict = Depends(require_superadmin)):
    """Daftar role dari OIDC (baca saja)."""
    return await fetch_directory("roles", admin.get("dashboard_token"))


@app.get("/api/admin/roles/{code}/impact")
async def get_admin_role_impact_endpoint(code: str, admin: dict = Depends(require_superadmin)):
    """Pratinjau dampak menonaktifkan/menghapus sebuah peran: user terdampak,
    jumlah izin resource MCP dan mode chat yang akan hilang. Dipanggil UI sebelum
    admin mengonfirmasi aksi, agar konsekuensinya jelas sebelum ditekan."""
    c_clean = code.strip().lower()
    if not get_role_by_code(c_clean):
        raise HTTPException(status_code=404, detail=f"Peran '{c_clean}' tidak ditemukan.")
    return get_role_impact(c_clean)


@app.post("/api/admin/roles")
async def create_admin_role_endpoint(
    req: AdminCreateRoleRequest,
    admin: dict = Depends(require_superadmin),
):
    raise HTTPException(status_code=405, detail="Identity master is managed by OIDC and is read-only here.")
    """Membuat peran kustom baru dengan inisialisasi kuota dan perizinan default-deny."""
    c_clean = req.code.strip().lower()
    if not re.match(r'^[a-z0-9_]{2,40}$', c_clean):
        raise HTTPException(
            status_code=400,
            detail="Kode peran hanya boleh terdiri dari huruf kecil, angka, garis bawah (_), dan panjang 2-40 karakter.",
        )
    if not req.label or not req.label.strip():
        raise HTTPException(status_code=400, detail="Label peran tidak boleh kosong.")

    pml = 5
    if req.per_minute_limit is not None:
        pml = req.per_minute_limit
    elif req.requests_per_minute is not None:
        pml = req.requests_per_minute

    try:
        new_role = create_role(
            code=c_clean,
            label=req.label.strip(),
            description=(req.description or "").strip(),
            color=(req.color or "zinc").strip().lower(),
            icon=(req.icon or "users").strip().lower(),
            can_modify_program=bool(req.can_modify_program),
            enabled=bool(req.enabled),
            sort_order=int(req.sort_order if req.sort_order is not None else 100),
            daily_token_limit=int(req.daily_token_limit if req.daily_token_limit is not None else 100000),
            per_minute_limit=int(pml),
        )
        return {"status": "success", "role": new_role}
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.error(f"Error create_admin_role_endpoint: {e}")
        raise HTTPException(status_code=500, detail="Gagal membuat peran baru.")


class AdminCloneRoleRequest(BaseModel):
    code: str
    label: str
    description: Optional[str] = ""


@app.post("/api/admin/roles/{source_code}/clone")
async def clone_admin_role_endpoint(
    source_code: str,
    req: AdminCloneRoleRequest,
    admin: dict = Depends(require_superadmin),
):
    raise HTTPException(status_code=405, detail="Identity master is managed by OIDC and is read-only here.")
    """Membuat peran baru dengan menyalin izin resource MCP dan mode chat dari peran sumber."""
    src_clean = source_code.strip().lower()
    c_clean = req.code.strip().lower()
    if not re.match(r'^[a-z0-9_]{2,40}$', c_clean):
        raise HTTPException(
            status_code=400,
            detail="Kode peran hanya boleh terdiri dari huruf kecil, angka, garis bawah (_), dan panjang 2-40 karakter.",
        )
    if not req.label or not req.label.strip():
        raise HTTPException(status_code=400, detail="Label peran tidak boleh kosong.")

    try:
        new_role = clone_role(
            source_code=src_clean,
            code=c_clean,
            label=req.label.strip(),
            description=(req.description or "").strip(),
        )
        return {"status": "success", "role": new_role}
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.error(f"Error clone_admin_role_endpoint: {e}")
        raise HTTPException(status_code=500, detail="Gagal mengkloning peran.")


@app.put("/api/admin/roles/{code}")
async def update_admin_role_endpoint(
    code: str,
    req: AdminUpdateRoleRequest,
    admin: dict = Depends(require_superadmin),
):
    raise HTTPException(status_code=405, detail="Identity master is managed by OIDC and is read-only here.")
    """Memperbarui informasi peran master."""
    c_clean = code.strip().lower()
    existing = get_role_by_code(c_clean)
    if not existing:
        raise HTTPException(status_code=404, detail=f"Peran '{c_clean}' tidak ditemukan.")

    try:
        updated = update_role(
            code=c_clean,
            label=req.label.strip() if req.label is not None else None,
            description=req.description.strip() if req.description is not None else None,
            color=req.color.strip().lower() if req.color is not None else None,
            icon=req.icon.strip().lower() if req.icon is not None else None,
            can_modify_program=req.can_modify_program,
            enabled=req.enabled,
            suspended=req.suspended,
            sort_order=req.sort_order,
        )
        return {"status": "success", "role": updated}
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.error(f"Error update_admin_role_endpoint: {e}")
        raise HTTPException(status_code=500, detail="Gagal memperbarui peran.")


@app.delete("/api/admin/roles/{code}")
async def delete_admin_role_endpoint(
    code: str,
    admin: dict = Depends(require_superadmin),
):
    raise HTTPException(status_code=405, detail="Identity master is managed by OIDC and is read-only here.")
    """Menghapus peran kustom jika tidak ada pengguna yang menggunakannya dan bukan peran sistem."""
    c_clean = code.strip().lower()
    try:
        delete_role(c_clean)
        return {"status": "success", "message": f"Peran '{c_clean}' berhasil dihapus."}
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.error(f"Error delete_admin_role_endpoint: {e}")
        raise HTTPException(status_code=500, detail="Gagal menghapus peran.")


@app.get("/api/admin/sessions")
async def get_admin_all_sessions_endpoint(
    limit: int = 50,
    admin: dict = Depends(require_superadmin),
):
    """Audit log: Mengambil seluruh sesi percakapan dari semua user."""
    return get_all_sessions_for_audit(limit=limit)


@app.get("/api/admin/sessions/{session_id}/messages")
async def get_admin_session_messages_endpoint(
    session_id: str,
    admin: dict = Depends(require_superadmin),
):
    return get_chat_messages(session_id)


# --- SKILL MANAGEMENT ENDPOINTS ---

class AdminCreateSkillRequest(BaseModel):
    name: str
    description: str = ""
    content: str
    tags: str = ""
    enabled: bool = True


class AdminUpdateSkillRequest(BaseModel):
    name: str = None
    description: str = None
    content: str = None
    tags: str = None
    enabled: bool = None


@app.get("/api/skills")
async def get_public_active_skills_endpoint(user: dict = Depends(get_current_user)):
    """Mengambil daftar ringkas skill aktif beserta tags untuk bantuan chat / autocomplete."""
    skills = get_skills(enabled_only=True)
    return [
        {
            "id": s["id"],
            "name": s["name"],
            "description": s["description"],
            "tags": s.get("tags", "") or "",
        }
        for s in skills
    ]


@app.get("/api/admin/skills")
async def get_admin_skills_endpoint(admin: dict = Depends(require_superadmin)):
    """Mengambil daftar seluruh skill modul/spesialisasi."""
    return get_skills(enabled_only=False)


@app.post("/api/admin/skills")
async def create_skill_endpoint(
    req: AdminCreateSkillRequest,
    admin: dict = Depends(require_superadmin),
):
    """Membuat skill baru (oleh Super Admin)."""
    if not req.name or not req.name.strip():
        raise HTTPException(status_code=400, detail="Nama skill wajib diisi.")
    if not req.content or not req.content.strip():
        raise HTTPException(status_code=400, detail="Konten panduan skill (Markdown) wajib diisi.")

    try:
        new_skill = create_skill(
            name=req.name.strip(),
            description=req.description.strip(),
            content=req.content.strip(),
            tags=req.tags.strip() if req.tags else "",
            enabled=req.enabled,
        )
        return new_skill
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Gagal membuat skill: {str(e)}")


@app.put("/api/admin/skills/{skill_id}")
async def update_skill_endpoint(
    skill_id: int,
    req: AdminUpdateSkillRequest,
    admin: dict = Depends(require_superadmin),
):
    """Memperbarui skill yang ada."""
    try:
        updated = update_skill(
            skill_id=skill_id,
            name=req.name,
            description=req.description,
            content=req.content,
            tags=req.tags,
            enabled=req.enabled,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Skill tidak ditemukan.")
        return updated
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Gagal memperbarui skill: {str(e)}")


@app.delete("/api/admin/skills/{skill_id}")
async def delete_skill_endpoint(skill_id: int, admin: dict = Depends(require_superadmin)):
    """Menghapus skill berdasarkan ID."""
    ok = delete_skill(skill_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Skill tidak ditemukan atau gagal dihapus.")
    return {"status": "success", "message": f"Skill ID {skill_id} berhasil dihapus."}



# --- CHAT MODES & ACCESS CONTROL ENDPOINTS ---

class AdminCreateModeRequest(BaseModel):
    code: str
    name: str
    description: str = ""
    icon: str = "zap"
    provider: str = "nine_router"
    model: str = "ag/gemini-3.7-flash-medium"
    fallback_provider: Optional[str] = None
    fallback_model: Optional[str] = None
    max_iterations: int = 15
    enabled: bool = True
    is_default: bool = False
    sort_order: int = 0


class AdminUpdateModeRequest(BaseModel):
    code: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None
    icon: Optional[str] = None
    provider: Optional[str] = None
    model: Optional[str] = None
    fallback_provider: Optional[str] = None
    fallback_model: Optional[str] = None
    max_iterations: Optional[int] = None
    enabled: Optional[bool] = None
    is_default: Optional[bool] = None
    sort_order: Optional[int] = None
    analysis_depth: Optional[str] = None
    require_evidence: Optional[bool] = None
    max_review_cycles: Optional[int] = None
    rag_call_budget: Optional[int] = None


class AdminReorderModesRequest(BaseModel):
    mode_ids: list[int]


class AdminToggleModeMasterRequest(BaseModel):
    enabled: bool


class AdminUpdateRoleModeRequest(BaseModel):
    role: str
    mode_code: str
    enabled: Optional[bool] = None
    allowed: Optional[bool] = None


class AdminUserModeOverrideItem(BaseModel):
    mode_code: str
    state: Optional[str] = None  # "inherit" | "allow" | "deny"
    enabled: Optional[bool] = None


class AdminUpdateUserModeRequest(BaseModel):
    mode_code: Optional[str] = None
    state: Optional[str] = None
    enabled: Optional[bool] = None
    items: Optional[list[AdminUserModeOverrideItem]] = None


@app.get("/api/modes")
async def get_user_modes_endpoint(user: Optional[dict] = Depends(get_current_user_optional)):
    """Mengambil daftar mode chat yang tersedia untuk role user saat ini (mendukung multi-role dan user overrides)."""
    username = user.get("username", "guest") if user else "guest"
    is_guest = not user or bool(user.get("is_guest", True))
    token_roles = (user.get("roles") or [user.get("role", "user")]) if user else ["guest"]
    if is_guest or not username or username == "guest":
        active_roles = token_roles if isinstance(token_roles, list) else [token_roles]
    else:
        try:
            active_roles = database.get_user_roles(username, active_only=True)
        except Exception:
            active_roles = token_roles if isinstance(token_roles, list) else [token_roles]
    if isinstance(active_roles, str):
        active_roles = [active_roles]
    elif not active_roles:
        active_roles = ["user"]

    modes = get_modes_for_user(username, active_roles)
    modes.sort(key=lambda x: x.get("sort_order", 0))

    cfg = get_system_config()
    return {
        "chat_modes_enabled": cfg.get("chat_modes_enabled", True),
        "modes": modes,
    }


@app.get("/api/admin/modes")
async def get_admin_modes_endpoint(admin: dict = Depends(require_superadmin)):
    """Mengambil seluruh mode chat lengkap dengan konfigurasi model dan master switch."""
    modes = get_chat_modes(enabled_only=False)
    cfg = get_system_config()
    return {
        "chat_modes_enabled": cfg.get("chat_modes_enabled", True),
        "modes": modes,
    }


@app.post("/api/admin/modes")
async def create_mode_endpoint(req: AdminCreateModeRequest, admin: dict = Depends(require_superadmin)):
    """Membuat mode chat baru."""
    if not req.code or not req.code.strip():
        raise HTTPException(status_code=400, detail="Kode mode wajib diisi.")
    if not req.name or not req.name.strip():
        raise HTTPException(status_code=400, detail="Nama mode wajib diisi.")
    if not req.provider or not req.provider.strip():
        raise HTTPException(status_code=400, detail="AI Provider wajib dipilih.")
    if not req.model or not req.model.strip():
        raise HTTPException(status_code=400, detail="Model wajib diisi.")

    code_clean = req.code.strip().lower()
    existing = get_chat_mode_by_code(code_clean)
    if existing:
        raise HTTPException(status_code=400, detail=f"Mode dengan kode '{code_clean}' sudah ada.")

    try:
        new_mode = create_chat_mode(
            code=code_clean,
            name=req.name.strip(),
            description=req.description.strip(),
            icon=req.icon.strip() if req.icon else "zap",
            provider=req.provider.strip(),
            model=req.model.strip(),
            fallback_provider=req.fallback_provider.strip() if req.fallback_provider else None,
            fallback_model=req.fallback_model.strip() if req.fallback_model else None,
            max_iterations=req.max_iterations or 15,
            enabled=req.enabled,
            is_default=req.is_default,
            sort_order=req.sort_order or 0,
        )
        return new_mode
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Gagal membuat mode chat: {str(e)}")



@app.get("/api/admin/modes/roles")
async def get_role_modes_endpoint(admin: dict = Depends(require_superadmin)):
    """Mengambil matrix hak akses mode chat per role."""
    matrix = get_role_modes()
    cfg = get_system_config()
    return {
        "chat_modes_enabled": cfg.get("chat_modes_enabled", True),
        "matrix": matrix,
        "roles": await fetch_directory("roles", admin.get("dashboard_token")),
    }


@app.put("/api/admin/modes/roles")
async def set_role_mode_endpoint(req: AdminUpdateRoleModeRequest, admin: dict = Depends(require_superadmin)):
    """Mengubah hak akses mode untuk suatu role."""
    cfg = get_system_config()
    if not cfg.get("chat_modes_enabled", True):
        raise HTTPException(
            status_code=400,
            detail="Fitur mode chat sedang dinonaktifkan secara global. Aktifkan master switch terlebih dahulu untuk mengubah perizinan."
        )

    mode = get_chat_mode_by_code(req.mode_code)
    if not mode:
        raise HTTPException(status_code=404, detail=f"Mode dengan kode '{req.mode_code}' tidak ditemukan.")

    role_clean = (req.role or "").strip().lower()
    directory_roles = await fetch_directory("roles", admin.get("dashboard_token"))
    if not any(str(role.get("code") or "").lower() == role_clean for role in directory_roles):
        raise HTTPException(status_code=404, detail=f"Peran '{req.role}' tidak ditemukan.")

    target_enabled = req.enabled if req.enabled is not None else (req.allowed if req.allowed is not None else True)
    ok = set_role_mode(role_clean, req.mode_code, target_enabled)
    if not ok:
        raise HTTPException(status_code=500, detail="Gagal menyimpan perizinan role mode.")
    return {"status": "success", "role": req.role, "mode_code": req.mode_code, "enabled": target_enabled, "allowed": target_enabled}


@app.post("/api/admin/modes/enabled")
async def toggle_chat_modes_master_endpoint(req: AdminToggleModeMasterRequest, admin: dict = Depends(require_superadmin)):
    """Mengaktifkan atau menonaktifkan master switch fitur mode chat."""
    ok = update_system_config(chat_modes_enabled=req.enabled)
    if not ok:
        raise HTTPException(status_code=500, detail="Gagal mengubah status master switch mode chat.")
    return {"status": "success", "chat_modes_enabled": req.enabled}


@app.put("/api/admin/modes/{mode_id}")
async def update_mode_endpoint(mode_id: int, req: AdminUpdateModeRequest, admin: dict = Depends(require_superadmin)):
    """Memperbarui mode chat."""
    existing = get_chat_mode_by_id(mode_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Mode chat tidak ditemukan.")

    if req.code is not None:
        code_clean = req.code.strip().lower()
        if not code_clean:
            raise HTTPException(status_code=400, detail="Kode mode tidak boleh kosong.")
        other = get_chat_mode_by_code(code_clean)
        if other and other["id"] != mode_id:
            raise HTTPException(status_code=400, detail=f"Mode dengan kode '{code_clean}' sudah digunakan.")
        req.code = code_clean

    try:
        updated = update_chat_mode(
            mode_id=mode_id,
            code=req.code,
            name=req.name.strip() if req.name is not None else None,
            description=req.description.strip() if req.description is not None else None,
            icon=req.icon.strip() if req.icon is not None else None,
            provider=req.provider.strip() if req.provider is not None else None,
            model=req.model.strip() if req.model is not None else None,
            fallback_provider=req.fallback_provider.strip() if req.fallback_provider is not None else None,
            fallback_model=req.fallback_model.strip() if req.fallback_model is not None else None,
            max_iterations=req.max_iterations,
            enabled=req.enabled,
            is_default=req.is_default,
            sort_order=req.sort_order,
            analysis_depth=req.analysis_depth.strip() if req.analysis_depth is not None else None,
            require_evidence=req.require_evidence,
            max_review_cycles=req.max_review_cycles,
            rag_call_budget=req.rag_call_budget,
        )
        return updated
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Gagal memperbarui mode chat: {str(e)}")


@app.delete("/api/admin/modes/{mode_id}")
async def delete_mode_endpoint(mode_id: int, admin: dict = Depends(require_superadmin)):
    """Menghapus mode chat."""
    existing = get_chat_mode_by_id(mode_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Mode chat tidak ditemukan.")

    if existing.get("is_default"):
        raise HTTPException(
            status_code=400,
            detail="Mode default tidak dapat dihapus. Tetapkan mode lain sebagai default terlebih dahulu."
        )

    all_modes = get_chat_modes()
    cfg = get_system_config()
    if cfg.get("chat_modes_enabled", True) and len(all_modes) <= 1:
        raise HTTPException(
            status_code=400,
            detail="Tidak dapat menghapus seluruh mode saat fitur mode chat aktif. Nonaktifkan master switch terlebih dahulu."
        )

    ok = delete_chat_mode(mode_id)
    if not ok:
        raise HTTPException(status_code=400, detail="Gagal menghapus mode chat.")
    return {"status": "success", "message": f"Mode '{existing['name']}' berhasil dihapus."}


@app.post("/api/admin/modes/{mode_id}/default")
async def set_default_mode_endpoint(mode_id: int, admin: dict = Depends(require_superadmin)):
    """Menetapkan mode chat sebagai default."""
    existing = get_chat_mode_by_id(mode_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Mode chat tidak ditemukan.")
    ok = set_default_chat_mode(mode_id)
    if not ok:
        raise HTTPException(status_code=400, detail="Gagal menetapkan mode default.")
    return {"status": "success", "message": f"Mode '{existing['name']}' berhasil dijadikan default."}


@app.post("/api/admin/modes/reorder")
async def reorder_modes_endpoint(req: AdminReorderModesRequest, admin: dict = Depends(require_superadmin)):
    """Perbarui urutan sort_order seluruh mode chat."""
    from database import reorder_chat_modes, get_chat_modes
    if not req.mode_ids:
        raise HTTPException(status_code=400, detail="Daftar ID mode tidak boleh kosong.")
    ok = reorder_chat_modes(req.mode_ids)
    if not ok:
        raise HTTPException(status_code=500, detail="Gagal menyimpan urutan mode.")
    return {"status": "success", "message": "Urutan mode berhasil diperbarui.", "modes": get_chat_modes()}


@app.get("/api/admin/models/available")
async def get_admin_available_models_endpoint(
    provider: Optional[str] = None,
    admin: dict = Depends(require_superadmin),
):
    """Mendapatkan daftar model AI yang tersedia/terdeteksi per provider gateway secara dinamis."""
    import httpx
    cfg = get_system_config()

    results = {}
    target_providers = [provider.lower().strip()] if provider else ["9router", "local_llm", "openrouter"]

    # 1. 9Router
    if any(p in target_providers for p in ("9router", "nine_router")):
        b_url = (cfg.get("nine_router_base_url") or getattr(settings, "nine_router_base_url", None) or "http://192.168.88.83:20128/v1").rstrip("/")
        api_key = (cfg.get("nine_router_api_key") or getattr(settings, "nine_router_api_key", "") or "").strip()
        models = []
        online = False
        msg = ""

        fallback_models = [
            "ag/gemini-3.7-flash-medium",
            "ag/gemini-2.5-pro",
            "ag/claude-3-5-sonnet",
            "ag/gpt-4o",
            "ag/deepseek-r1",
        ]

        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        try:
            target_url = f"{b_url}/models"
            async with httpx.AsyncClient(timeout=3.5) as client:
                resp = await client.get(target_url, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    raw_items = data.get("data") if isinstance(data, dict) and "data" in data else (data.get("models") if isinstance(data, dict) else [])
                    if isinstance(raw_items, list):
                        for item in raw_items:
                            m_id = item.get("id") if isinstance(item, dict) else str(item)
                            if m_id and m_id not in models:
                                models.append(m_id)
                    online = True
                    msg = f"Connected ({len(models)} models available)"
        except Exception as e:
            logger.warning(f"Gagal mendeteksi model 9Router ({b_url}): {e}")
            msg = f"Offline / Fallback presets ({str(e)})"

        if not models:
            models = fallback_models

        results["9router"] = {
            "provider": "9router",
            "online": online,
            "models": models,
            "message": msg,
        }
        results["nine_router"] = results["9router"]

    # 2. LLM Local (Ollama)
    if any(p in target_providers for p in ("local_llm", "local", "ollama")):
        b_url = (cfg.get("local_llm_base_url") or getattr(settings, "local_llm_base_url", None) or "http://192.168.1.166:11434/v1").rstrip("/")
        api_key = (cfg.get("local_llm_api_key") or getattr(settings, "local_llm_api_key", "") or "").strip()
        models = []
        online = False
        msg = ""

        fallback_models = [
            "qwen3.8:latest",
            "qwen2.5:7b",
            "deepseek-r1:8b",
            "llama3.1:latest",
            "mistral:latest",
        ]

        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        try:
            target_url = f"{b_url}/models"
            async with httpx.AsyncClient(timeout=3.5) as client:
                resp = await client.get(target_url, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    raw_items = data.get("data") if isinstance(data, dict) and "data" in data else []
                    if isinstance(raw_items, list):
                        for item in raw_items:
                            m_id = item.get("id") if isinstance(item, dict) else str(item)
                            if m_id and m_id not in models:
                                models.append(m_id)

                if not models:
                    root_url = re.sub(r"/v1/?$", "", b_url)
                    tags_resp = await client.get(f"{root_url}/api/tags", headers=headers)
                    if tags_resp.status_code == 200:
                        tdata = tags_resp.json()
                        raw_models = tdata.get("models") if isinstance(tdata, dict) else []
                        if isinstance(raw_models, list):
                            for rm in raw_models:
                                m_name = rm.get("name") if isinstance(rm, dict) else str(rm)
                                if m_name and m_name not in models:
                                    models.append(m_name)

            if models:
                online = True
                msg = f"Connected ({len(models)} local models in Ollama)"
        except Exception as e:
            logger.warning(f"Gagal mendeteksi model LLM Local ({b_url}): {e}")
            msg = f"Offline / Fallback presets ({str(e)})"

        if not models:
            models = fallback_models

        results["local_llm"] = {
            "provider": "local_llm",
            "online": online,
            "models": models,
            "message": msg,
        }

    # 3. OpenRouter
    if any(p in target_providers for p in ("openrouter",)):
        api_key = (cfg.get("openrouter_api_key") or getattr(settings, "openrouter_api_key", "") or "").strip()
        models = []
        online = False
        msg = ""

        curated_openrouter = [
            "openrouter/auto",
            "openrouter/free",
            "anthropic/claude-3.5-sonnet",
            "google/gemini-2.0-flash-exp:free",
            "google/gemini-flash-1.5",
            "meta-llama/llama-3.3-70b-instruct",
            "deepseek/deepseek-chat",
            "deepseek/deepseek-r1",
            "openai/gpt-4o-mini",
            "openai/gpt-4o",
            "qwen/qwen-2.5-72b-instruct",
            "mistralai/mistral-large-2407",
        ]

        try:
            headers = {}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            async with httpx.AsyncClient(timeout=4.0) as client:
                resp = await client.get("https://openrouter.ai/api/v1/models", headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    raw_items = data.get("data") if isinstance(data, dict) and "data" in data else []
                    live_ids = []
                    if isinstance(raw_items, list):
                        for item in raw_items:
                            m_id = item.get("id") if isinstance(item, dict) else str(item)
                            if m_id:
                                live_ids.append(m_id)
                    if live_ids:
                        online = True
                        msg = f"Connected ({len(live_ids)} models available)"
                        ordered = [m for m in curated_openrouter if m in live_ids]
                        remainder = [m for m in live_ids if m not in ordered]
                        models = ordered + remainder
        except Exception as e:
            logger.warning(f"Gagal mengambil model dari OpenRouter API: {e}")
            msg = f"Offline / Fallback presets ({str(e)})"

        if not models:
            models = curated_openrouter

        results["openrouter"] = {
            "provider": "openrouter",
            "online": online,
            "models": models,
            "message": msg,
        }

    return {"status": "success", "providers": results}



class AdminUserModeOverrideItem(BaseModel):
    mode_code: str
    state: Optional[str] = None  # "inherit" | "allow" | "deny"
    enabled: Optional[bool] = None


class AdminUpdateUserModeRequest(BaseModel):
    mode_code: Optional[str] = None
    state: Optional[str] = None
    enabled: Optional[bool] = None
    items: Optional[List[AdminUserModeOverrideItem]] = None


@app.get("/api/admin/modes/users")
async def get_admin_modes_users_endpoint(admin: dict = Depends(require_superadmin)):
    """Mendapatkan daftar pengguna beserta ringkasan status override mode chat."""
    users = await fetch_directory("users", admin.get("dashboard_token"))
    all_ovrs = get_all_user_mode_overrides()
    ovrs_by_user = {}
    for o in all_ovrs:
        u = o["username"].lower()
        if u not in ovrs_by_user:
            ovrs_by_user[u] = []
        ovrs_by_user[u].append(o)

    result = []
    for u in users:
        u_name = u.get("username") or ""
        oidc_sub = str(u.get("id") or "").strip()
        if not oidc_sub:
            continue
        u_ovrs = ovrs_by_user.get(u_name.lower(), [])
        result.append({
            "username": u_name,
            "oidc_sub": oidc_sub,
            "full_name": u.get("full_name") or "",
            "role": u.get("role") or "",
            "roles": u.get("roles") or [],
            "division_name": u.get("division_name"),
            "override_count": len(u_ovrs),
            "overrides": u_ovrs,
        })
    return result


async def _oidc_mode_user(username: str, admin: dict) -> dict:
    users = await fetch_directory("users", admin.get("dashboard_token"))
    match = next((u for u in users if str(u.get("username") or "").lower() == username.lower()), None)
    if not match or not match.get("id"):
        raise HTTPException(status_code=404, detail=f"Pengguna '{username}' tidak ditemukan di OIDC.")
    return match


@app.get("/api/admin/modes/users/{username}")
async def get_admin_user_modes_matrix_endpoint(username: str, admin: dict = Depends(require_superadmin)):
    """Mengambil matriks mode chat untuk pengguna tertentu, termasuk role baseline, user override, dan effective allowed."""
    directory_user = await _oidc_mode_user(username, admin)
    res = get_user_modes_matrix(directory_user["username"], oidc_roles=directory_user.get("roles") or [])
    if res.get("error"):
        if res["error"] == "User not found":
            raise HTTPException(status_code=404, detail=f"Pengguna '{username}' tidak ditemukan.")
        raise HTTPException(status_code=500, detail="Matriks mode chat gagal dimuat.")
    res["username"] = directory_user["username"]
    res["full_name"] = directory_user.get("full_name") or ""
    return res


@app.put("/api/admin/modes/users/{username}")
async def update_admin_user_modes_endpoint(username: str, req: AdminUpdateUserModeRequest, admin: dict = Depends(require_superadmin)):
    """Menyimpan override izin mode chat untuk pengguna tertentu (tri-state: inherit, allow, deny)."""
    directory_user = await _oidc_mode_user(username, admin)
    mode_username = directory_user["username"]

    items_to_process = []
    if req.items is not None:
        items_to_process = req.items
    elif req.mode_code:
        items_to_process = [AdminUserModeOverrideItem(
            mode_code=req.mode_code,
            state=req.state,
            enabled=req.enabled,
        )]

    if not items_to_process:
        raise HTTPException(status_code=400, detail="Tidak ada data mode yang diperbarui.")

    success_count = 0
    for item in items_to_process:
        m_code = (item.mode_code or "").strip().lower()
        if not m_code:
            continue
        st = item.state
        if st is None and item.enabled is not None:
            st = "allow" if item.enabled else "deny"
        elif st is None:
            st = "inherit"

        ok = set_user_mode_override(mode_username, m_code, st)
        if ok:
            success_count += 1

    matrix = get_user_modes_matrix(mode_username, oidc_roles=directory_user.get("roles") or [])
    if matrix.get("error"):
        raise HTTPException(status_code=500, detail="Matriks mode chat gagal dimuat.")
    matrix["username"] = directory_user["username"]
    matrix["full_name"] = directory_user.get("full_name") or ""
    return {
        "status": "success",
        "username": username,
        "updated": success_count,
        "matrix": matrix,
    }



# --- DYNAMIC MCP SERVERS ADMIN ENDPOINTS ---

@app.get("/api/admin/mcp/servers")
async def get_admin_mcp_servers_endpoint(admin: dict = Depends(require_superadmin)):
    """Mengambil status live seluruh server MCP upstream terdaftar."""
    st = await mcp_manager.check_servers_status()
    return {"servers": list(st.values()) if isinstance(st, dict) else []}


@app.get("/api/admin/mcp/registry")
async def get_admin_mcp_registry_endpoint(admin: dict = Depends(require_superadmin)):
    """Konfigurasi URL lokal yang dapat diedit, terpisah dari status live Dashboard MCP."""
    return {"servers": database.list_mcp_servers()}


@app.post("/api/admin/mcp/servers")
async def create_admin_mcp_server_endpoint(req: CreateMcpServerRequest, admin: dict = Depends(require_superadmin)):
    result = database.save_mcp_server(
        sid=req.id,
        name=req.name,
        url=req.url,
        enabled=getattr(req, "enabled", True),
        auth_token=getattr(req, "auth_token", None),
    )
    if not result:
        raise HTTPException(status_code=500, detail="Gagal menyimpan server MCP.")
    return {"success": True, "server": result}


@app.put("/api/admin/mcp/servers/{server_id}")
async def update_admin_mcp_server_endpoint(server_id: str, req: UpdateMcpServerRequest, admin: dict = Depends(require_superadmin)):
    result = database.update_mcp_server(
        server_id,
        name=getattr(req, "name", None),
        url=getattr(req, "url", None),
        enabled=getattr(req, "enabled", None),
        auth_token=getattr(req, "auth_token", None),
    )
    if not result:
        raise HTTPException(status_code=404, detail="Server MCP tidak ditemukan.")
    return {"success": True, "server": result}


@app.delete("/api/admin/mcp/servers/{server_id}")
async def delete_admin_mcp_server_endpoint(server_id: str, admin: dict = Depends(require_superadmin)):
    ok = database.delete_mcp_server(server_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Server MCP tidak ditemukan.")
    return {"success": True}
@app.post("/api/admin/mcp/test")
async def test_admin_mcp_connection_endpoint(req: TestMcpConnectionRequest, admin: dict = Depends(require_superadmin)):
    """Uji konektivitas real-time ke gateway MCP (latensi ms, status online, dan pendeteksian tools)."""
    url = req.url
    headers = dict(req.headers or {})
    transport = req.transport_type or "http"
    auth_token = getattr(req, "auth_token", "") or ""

    # Cari konfigurasi dari database jika server_id diberikan
    if req.server_id:
        from database import get_mcp_server
        srv = get_mcp_server(req.server_id, include_auth=True)
        if srv:
            if not url:
                url = srv.get("url")
            if not auth_token and srv.get("auth_token"):
                auth_token = srv.get("auth_token")
            if srv.get("headers"):
                for k, v in srv["headers"].items():
                    headers.setdefault(k, v)

    # Coba ambil token bearer dari sesi admin jika belum ada token
    from auth import get_dashboard_access_token
    token = get_dashboard_access_token() or admin.get("access_token") or admin.get("dashboard_token")
    if not token and not auth_token:
        # Coba cari dari sesi aktif terakhir di database jika ada
        try:
            from database import get_engine, text, decrypt_fernet
            with get_engine().connect() as conn:
                enc = conn.execute(text("SELECT dashboard_token_encrypted FROM ai_assistant_dev.user_sessions WHERE is_active = TRUE AND dashboard_token_encrypted IS NOT NULL ORDER BY created_at DESC LIMIT 1;")).scalar()
                if enc:
                    dec = decrypt_fernet(enc)
                    if dec:
                        try:
                            import json
                            p = json.loads(dec)
                            token = p.get("access_token") or dec
                        except Exception:
                            token = dec
        except Exception:
            pass

    if token and "Authorization" not in headers and not auth_token:
        headers["Authorization"] = f"Bearer {token}"

    if not url:
        return {
            "success": False,
            "online": False,
            "latency_ms": 0,
            "tool_count": 0,
            "message": "URL endpoint MCP wajib diisi untuk pengetesan koneksi."
        }

    try:
        result = await mcp_manager.test_connection(
            url=url,
            auth_token=auth_token,
            headers=headers,
            transport_type=transport
        )
        # Jika pengetesan SAP gagal karena 401/403 dan tersedia token API gateway sistem, coba retry
        if (
            not result.get("success")
            and (req.server_id == "sap" or "mcp-sap" in (url or ""))
            and getattr(settings, "dashboard_mcp_api_token", None)
            and ("401" in result.get("message", "") or "403" in result.get("message", ""))
        ):
            fallback_res = await mcp_manager.test_connection(
                url=url,
                auth_token=settings.dashboard_mcp_api_token,
                headers={"Content-Type": "application/json"},
                transport_type=transport
            )
            if fallback_res.get("success"):
                return fallback_res
        return result
    except Exception as ex:
        logger.error(f"Gagal menguji koneksi MCP {url}: {ex}")
        return {
            "success": False,
            "online": False,
            "latency_ms": 0,
            "tool_count": 0,
            "message": f"Pengetesan gagal: {str(ex)}"
        }


# --- CHAT ---

DEFAULT_PENDING_DAILY_TOKEN_LIMIT = 1_000_000


def _batas_pengguna(oidc_sub: str, penegakan_aktif: bool) -> tuple[dict, bool]:
    """Kembalikan batas efektif serta status apakah admin sudah menyimpannya."""
    configured = get_user_token_limit(oidc_sub)
    if configured is not None:
        return configured, True
    if penegakan_aktif:
        return {
            "daily_token_limit": DEFAULT_PENDING_DAILY_TOKEN_LIMIT,
            "per_minute_limit": DEFAULT_PENDING_BURST_TOKEN_LIMIT,
        }, False
    return {"daily_token_limit": 0, "per_minute_limit": 0}, False


def _batas_peran(role: Union[str, list, None]) -> dict:
    roles = [role] if isinstance(role, str) else (role or ["user"])
    if "superadmin" in roles:
        return {"daily_token_limit": 0, "per_minute_limit": 0}

    # Filter hanya peran yang izinnya masih berlaku (suspended = FALSE). Peran yang
    # sekadar 'enabled=FALSE' (disembunyikan dari penetapan baru) TETAP dihitung di
    # sini karena pemegangnya yang sudah ada tidak kehilangan kuota hanya karena itu.
    from database import get_active_role_codes
    active_role_codes = get_active_role_codes()
    active_roles = [r for r in roles if r.lower() in active_role_codes]
    if not active_roles:
        active_roles = ["user"]

    all_limits = get_role_limits()
    daily_limits = []
    minute_limits = []

    for r in active_roles:
        b = all_limits.get(r.lower(), {"daily_token_limit": 0, "per_minute_limit": 0})
        daily_limits.append(b.get("daily_token_limit", 0))
        minute_limits.append(b.get("per_minute_limit", 0))

    # Resolusi harian: bila ada peran yang 0 (unlimited), maka unlimited (0).
    # Bila seluruh peran memiliki batas tertentu (>0), ambil batas tertinggi (paling permisif).
    if any(d <= 0 for d in daily_limits):
        effective_daily = 0
    else:
        effective_daily = max(daily_limits)

    # Resolusi per-menit: bila ada peran yang 0 (unlimited), maka unlimited (0).
    # Bila seluruh peran memiliki batas tertentu (>0), ambil batas tertinggi.
    if any(m <= 0 for m in minute_limits):
        effective_minute = 0
    else:
        effective_minute = max(minute_limits)

    return {"daily_token_limit": effective_daily, "per_minute_limit": effective_minute}


def status_kuota(oidc_sub: str, role: Union[str, list, None]) -> dict:
    """Ringkasan kuota untuk subjek OIDC yang ditampilkan maupun ditegakkan."""
    cfg = get_system_config()
    aktif = bool(cfg.get("token_limit_enabled"))
    batas, limit_configured = _batas_pengguna(oidc_sub, aktif)
    pakai = get_token_usage(oidc_sub)

    harian = batas["daily_token_limit"]
    terpakai = pakai["total_tokens"]
    sisa = None if harian <= 0 else max(0, harian - terpakai)
    persen = None if harian <= 0 else min(100, round(terpakai * 100 / harian))

    primary_role = role[0] if isinstance(role, list) and role else (role or "user")

    return {
        "enforced": aktif,
        "unlimited": harian <= 0,
        "daily_token_limit": harian,
        "per_minute_limit": batas["per_minute_limit"],
        "used_tokens": terpakai,
        "remaining_tokens": sisa,
        "used_percent": persen,
        "requests_today": pakai["requests"],
        "estimated": pakai["estimated"],
        "usage_date": pakai["usage_date"],
        "role": primary_role,
        "roles": [role] if isinstance(role, str) else (role or ["user"]),
        "limit_scope": "oidc_sub",
        "limit_configured": limit_configured,
        "limit_status": "configured" if limit_configured else "pending",
    }


def _tegakkan_kuota(oidc_sub: str, role: Union[str, list, None]) -> None:
    """Tolak permintaan bila kuota subjek OIDC habis atau terlalu beruntun."""
    cfg = get_system_config()
    if not cfg.get("token_limit_enabled"):
        return

    batas, _limit_configured = _batas_pengguna(oidc_sub, True)

    per_menit = batas["per_minute_limit"]
    if per_menit > 0 and hitung_permintaan_semenit(oidc_sub) >= per_menit:
        raise HTTPException(
            status_code=429,
            detail=(
                f"Terlalu banyak permintaan beruntun (batas {per_menit} per menit). "
                "Tunggu sebentar lalu coba lagi."
            ),
        )

    harian = batas["daily_token_limit"]
    if harian > 0:
        terpakai = get_token_usage(oidc_sub)["total_tokens"]
        if terpakai >= harian:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"Kuota token harian Anda sudah habis ({terpakai:,} dari {harian:,} token). "
                    "Kuota dihitung ulang setiap tengah malam. Hubungi administrator bila "
                    "Anda membutuhkan tambahan."
                ).replace(",", "."),
            )


def _guest_client_key(request: Request) -> str:
    """Kunci kuota tamu berbasis alamat IP klien."""
    return _client_ip(request)


# Registry in-memory untuk melacak proses chat yang sedang berjalan di background.
# Memungkinkan frontend (saat pindah tab, minimize HP, atau membuka ulang tab)
# mengecek progres real-time dan mengambil jawaban final tanpa membatalkan proses.
_active_chat_jobs: dict[str, dict] = {}


def _update_job_steps(job: dict, event: dict) -> list[dict]:
    """Perbarui daftar checklist checkpoint pada job aktif secara konsisten dengan frontend."""
    now_ms = int(time.time() * 1000)

    def _norm(val: Any) -> str:
        return re.sub(r"[….]+$", "", str(val or "")).strip().lower()

    prev_list = list(job.get("steps") or [])
    stage = str(event.get("stage") or "")
    incoming_label = str(event.get("label") or "").strip()
    incoming_norm = _norm(incoming_label)
    incoming_server = str(event.get("server") or "").strip().lower()
    step_num = int(event.get("step") or 0)

    if stage == "done":
        finalized = []
        for item in prev_list:
            st = item.get("status")
            if st == "running":
                finalized.append({
                    **item,
                    "status": "done",
                    "durationMs": max(100, now_ms - int(item.get("startedAt") or now_ms)),
                })
            elif st == "done":
                finalized.append(item)
        job["steps"] = finalized
        return finalized

    plan = event.get("plan")
    if isinstance(plan, list) and plan:
        completed_so_far = []
        for item in prev_list:
            st = item.get("status")
            if st == "running":
                completed_so_far.append({
                    **item,
                    "status": "done",
                    "durationMs": max(100, now_ms - int(item.get("startedAt") or now_ms)),
                })
            elif st == "done":
                completed_so_far.append(item)
        planned_pending = [
            {
                "id": p.get("id") or f"srv-plan-{idx}",
                "stage": p.get("stage") or "thinking",
                "label": str(p.get("label") or "").strip(),
                "server": str(p.get("server") or "").strip().lower(),
                "startedAt": None,
                "status": "pending",
            }
            for idx, p in enumerate(plan)
            if isinstance(p, dict)
        ]
        working = completed_so_far + planned_pending
    else:
        working = [dict(item) for item in prev_list]

    for curr in working:
        if curr.get("status") == "running":
            same_connecting = curr.get("stage") == "connecting" and stage == "connecting"
            same_step = (
                curr.get("stage") == stage
                and str(curr.get("server") or "").lower() == incoming_server
                and (_norm(curr.get("label")) == incoming_norm or not incoming_norm)
            )
            if same_connecting or same_step:
                job["steps"] = working
                return working
            break

    closed = []
    for item in working:
        if item.get("status") == "running":
            closed.append({
                **item,
                "status": "done",
                "durationMs": max(100, now_ms - int(item.get("startedAt") or now_ms)),
            })
        else:
            closed.append(item)

    match_idx = -1
    if stage == "tool":
        for idx, item in enumerate(closed):
            if item.get("status") == "pending" and item.get("stage") == "tool":
                srv = item.get("server") or ""
                if (srv and srv == incoming_server) or not srv:
                    match_idx = idx
                    break
    elif stage == "thinking":
        for idx, item in enumerate(closed):
            if item.get("status") == "pending" and item.get("stage") == "thinking":
                lbl = _norm(item.get("label"))
                if (
                    lbl == incoming_norm
                    or (step_num > 1 and ("formul" in lbl or "menyusun" in lbl))
                ):
                    match_idx = idx
                    break
        if match_idx == -1:
            for idx, item in enumerate(closed):
                if item.get("status") == "pending" and item.get("stage") == "thinking":
                    match_idx = idx
                    break
    else:
        for idx, item in enumerate(closed):
            if item.get("status") == "pending" and item.get("stage") == stage:
                match_idx = idx
                break

    if match_idx != -1:
        target = closed[match_idx]
        closed[match_idx] = {
            **target,
            "label": incoming_label or target.get("label", ""),
            "server": incoming_server or target.get("server", ""),
            "step": step_num,
            "startedAt": now_ms,
            "status": "running",
        }
        next_list = closed
    else:
        new_step = {
            "id": f"srv-{now_ms}-{len(closed)}",
            "stage": stage,
            "label": incoming_label,
            "server": incoming_server,
            "step": step_num,
            "startedAt": now_ms,
            "status": "running",
        }
        first_pending = next((i for i, item in enumerate(closed) if item.get("status") == "pending"), -1)
        if first_pending != -1:
            next_list = closed[:first_pending] + [new_step] + closed[first_pending:]
        else:
            next_list = closed + [new_step]

    job["steps"] = next_list
    return next_list


@app.get("/api/sessions/{session_id}/status")
async def get_session_status_endpoint(
    session_id: str,
    user: dict = Depends(get_current_user),
):
    """Cek apakah sesi chat sedang memproses jawaban AI di background."""
    oidc_sub = _subjek_riwayat(user)
    if not oidc_sub or not session_belongs_to(session_id, oidc_sub):
        raise HTTPException(status_code=404, detail="Sesi percakapan tidak ditemukan.")
    job = _active_chat_jobs.get(session_id)
    if job and job.get("running"):
        # Pengaman agar job yatim > 10 menit tidak dianggap berjalan selamanya
        if time.time() - float(job.get("started_at") or 0) > 600:
            _active_chat_jobs.pop(session_id, None)
            return {"session_id": session_id, "running": False, "progress": None, "steps": []}
        return {
            "session_id": session_id,
            "running": True,
            "progress": job.get("progress"),
            "steps": job.get("steps") or [],
        }
    return {"session_id": session_id, "running": False, "progress": None, "steps": []}


@app.post("/api/chat/stream")
async def chat_stream_endpoint(
    request: Request,
    chat_req: ChatRequest,
    user: dict = Depends(get_current_user_optional),
):
    """Sama seperti /api/chat, tetapi melaporkan progres selama diproses.

    Dikirim sebagai Server-Sent Events sehingga pengguna melihat tahapan yang
    sedang berjalan alih-alih menunggu tanpa keterangan. Tidak ada perkiraan
    waktu: yang dilaporkan adalah langkah keberapa dari batas iterasi agen dan
    apa yang sedang dikerjakan.
    """
    is_guest = not user or bool(user.get("is_guest", True))
    dashboard_token = (user or {}).get("dashboard_token") or get_dashboard_access_token()
    dashboard_user_id = (user or {}).get("sub") or get_dashboard_user_id()
    dashboard_session_id = (user or {}).get("session_id") or get_dashboard_session_id()
    dashboard_username = (user or {}).get("username") or get_dashboard_username()
    if dashboard_token:
        set_dashboard_access_token(dashboard_token)
    if dashboard_user_id:
        set_dashboard_user_id(dashboard_user_id)
    if dashboard_session_id:
        set_dashboard_session_id(dashboard_session_id)
    if dashboard_username:
        set_dashboard_username(dashboard_username)
    queue: asyncio.Queue = asyncio.Queue()
    tracked_session_id: list[Optional[str]] = [chat_req.session_id]

    async def on_session(session_info: dict):
        sid = session_info.get("session_id")
        if sid:
            tracked_session_id[0] = sid
            init_label = "Connecting…" if chat_req.language == "en" else "Menghubungi asisten…"
            init_ts_ms = int(time.time() * 1000)
            _active_chat_jobs[sid] = {
                "running": True,
                "started_at": time.time(),
                "progress": {"stage": "connecting", "label": init_label, "step": 0, "max_steps": 15},
                "steps": [{
                    "id": f"srv-{init_ts_ms}-init",
                    "stage": "connecting",
                    "label": init_label,
                    "server": "",
                    "step": 0,
                    "startedAt": init_ts_ms,
                    "status": "running",
                }],
            }
        await queue.put({"type": "session", **session_info})

    async def on_progress(*args, **event):
        if args:
            keys = ["stage", "label", "step", "max_steps"]
            for i, arg in enumerate(args):
                if i < len(keys):
                    event[keys[i]] = arg
        sid = tracked_session_id[0]
        if sid and sid in _active_chat_jobs:
            _active_chat_jobs[sid]["progress"] = dict(event)
            _update_job_steps(_active_chat_jobs[sid], event)
        await queue.put({"type": "progress", **event})

    async def on_token(text: str = "", reset: bool = False):
        # `reset` dipakai ketika teks yang sudah mengalir ternyata bukan jawaban
        # akhir (mis. model justru memanggil tool), sehingga klien menghapusnya.
        if reset:
            await queue.put({"type": "token_reset"})
        elif text:
            await queue.put({"type": "token", "text": text})

    async def run():
        if dashboard_token:
            set_dashboard_access_token(dashboard_token)
        if dashboard_user_id:
            set_dashboard_user_id(dashboard_user_id)
        if dashboard_session_id:
            set_dashboard_session_id(dashboard_session_id)
        if dashboard_username:
            set_dashboard_username(dashboard_username)
        try:
            response = await _run_chat(
                request,
                chat_req,
                user,
                on_progress=on_progress,
                on_token=on_token,
                on_session=on_session,
            )
            await queue.put({"type": "result", "data": response.model_dump()})
        except HTTPException as e:
            await queue.put({"type": "error", "status": e.status_code, "detail": e.detail})
        except Exception:
            logger.exception("Chat streaming gagal")
            await queue.put({"type": "error", "status": 500, "detail": "Terjadi kesalahan saat memproses permintaan."})
        finally:
            sid = tracked_session_id[0]
            if sid:
                _active_chat_jobs.pop(sid, None)
            await queue.put(None)

    async def event_source():
        task = asyncio.create_task(run())
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=10.0)
                except asyncio.TimeoutError:
                    if task.done() and queue.empty():
                        break
                    # Kirim komentar SSE keepalive agar koneksi tidak diputus browser/proxy saat pindah tab
                    yield ": keepalive\n\n"
                    continue
                if event is None:
                    break
                yield f"data: {json.dumps(event)}\n\n"
        finally:
            # Jika klien menutup koneksi (mis. browser di-minimize di HP / tab ditutup):
            # Jangan batalkan tugas jika pengguna terdaftar, agar proses agen AI
            # tetap selesai di latar belakang server dan jawabannya tersimpan ke database.
            # Batalkan hanya jika pengguna adalah tamu (guest) tanpa sesi tersimpan.
            if is_guest and not task.done():
                task.cancel()

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # Cegah buffering di proxy yang belum dikonfigurasi.
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/chat/suggestions")
async def get_chat_suggestions_endpoint(
    lang: str = "id",
    refresh: bool = False,
    user: dict = Depends(get_current_user_optional),
):
    """Kembalikan 3 saran pertanyaan personal berbasis divisi, role, dan profil user."""
    from agent import generate_chat_suggestions, get_static_suggestions
    from database import get_user_by_username, get_recent_user_queries, get_division

    is_guest = user.get("is_guest", True)
    role = "guest"
    persona = ""
    recent_queries = []
    username = ""
    full_name = ""
    division_code = ""
    division_name = ""
    division_persona = ""
    job_level = "staff"

    if not is_guest and user.get("username"):
        username = user["username"]
        profile = get_user_by_username(username)
        if profile:
            role = profile.get("role", "user")
            persona = profile.get("assistant_persona", "")
            full_name = profile.get("full_name", "")
            division_code = profile.get("division_code") or ""
            division_name = profile.get("division_name") or ""
            job_level = profile.get("job_level") or "staff"
            if division_code:
                try:
                    div_info = get_division(division_code)
                    if div_info:
                        division_persona = div_info.get("persona") or ""
                        if not division_name:
                            division_name = div_info.get("name") or ""
                except Exception as e:
                    logger.warning(f"Gagal mengambil persona divisi '{division_code}': {e}")
        recent_queries = get_recent_user_queries(_subjek_riwayat(user), limit=6)

    sys_cfg = get_system_config()
    if not sys_cfg.get("ai_suggestions_enabled", True):
        fallback = get_static_suggestions(
            division_code=division_code,
            role=role,
            lang=lang,
            job_level=job_level,
        )
        return {"suggestions": list(fallback), "dynamic": False}

    suggestions = await generate_chat_suggestions(
        role=role,
        persona=persona,
        recent_queries=recent_queries,
        lang=lang,
        refresh=refresh,
        username=username,
        full_name=full_name,
        division_code=division_code,
        division_name=division_name,
        division_persona=division_persona,
        job_level=job_level,
    )
    is_dynamic = getattr(suggestions, "is_dynamic", True)
    return {"suggestions": list(suggestions), "dynamic": is_dynamic}


async def _run_chat(
    request: Request,
    chat_req: ChatRequest,
    user: dict,
    on_progress=None,
    on_token=None,
    on_session=None,
) -> ChatResponse:
    """Alur chat yang dipakai bersama endpoint biasa dan endpoint streaming."""
    dashboard_token = (user or {}).get("dashboard_token") or get_dashboard_access_token()
    dashboard_user_id = (user or {}).get("sub") or get_dashboard_user_id()
    dashboard_session_id = (user or {}).get("session_id") or get_dashboard_session_id()
    dashboard_username = (user or {}).get("username") or get_dashboard_username()
    if dashboard_token:
        set_dashboard_access_token(dashboard_token)
    if dashboard_user_id:
        set_dashboard_user_id(dashboard_user_id)
    if dashboard_session_id:
        set_dashboard_session_id(dashboard_session_id)
    if dashboard_username:
        set_dashboard_username(dashboard_username)
    is_guest = user.get("is_guest", True)
    oidc_sub = ""
    if is_guest:
        # Nilai konfigurasi dapat berubah dari panel admin; jangan mengandalkan global.
        if get_system_config().get("require_login", settings.require_login):
            raise HTTPException(
                status_code=401,
                detail="Autentikasi diperlukan. Silakan login terlebih dahulu untuk menggunakan AI Assistant.",
            )
        # Kuota harian ditegakkan di server; penghitung di browser tidak dipercaya.
        quota = consume_guest_quota(
            _guest_client_key(request), date.today().isoformat(), settings.guest_daily_limit
        )
        if not quota["allowed"]:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"Batas {quota['limit']} prompt gratis per hari untuk tamu sudah tercapai. "
                    "Silakan login untuk melanjutkan."
                ),
            )
        user_role, user_persona = "guest", ""
        active_session_id = None
        user_message_id = None
    else:
        profile = get_user_by_username(user["username"])
        if not profile:
            profile = get_user_by_username(user.get("sub", ""))
        if not profile:
            # Identitas dikelola oleh Dashboard OIDC; bila belum ada profil lokal,
            # gunakan atribut dari principal sesi.
            user_role = user.get("role")
            user_roles = user.get("roles") or []
            profile = {
                "username": user["username"],
                "role": user_role,
                "roles": user_roles,
                "assistant_persona": "",
                "division_code": None,
                "job_level": None,
            }
        user_roles = user.get("roles") or []
        user_role = user.get("role")
        user_persona = profile.get("assistant_persona", "")
        user_division = user.get("division_code")
        user_job_level = user.get("job_level")
        # Kuota diperiksa sebelum pekerjaan dimulai; menolak setelah model
        # menjawab berarti biayanya sudah terlanjur keluar.
        oidc_sub = _subject_kuota(user)
        if not oidc_sub:
            raise HTTPException(status_code=401, detail="Subjek OIDC tidak tersedia pada sesi.")
        _tegakkan_kuota(oidc_sub, user_roles)
        catat_permintaan(oidc_sub)

        user_message_id = None
        active_session_id = chat_req.session_id
        # Sesi yang dikirim klien harus benar-benar milik user tersebut.
        if active_session_id and not session_belongs_to(active_session_id, oidc_sub):
            raise HTTPException(status_code=404, detail="Sesi percakapan tidak ditemukan.")

        initial_title = None
        if not active_session_id:
            from database import _bersihkan_judul_awal
            initial_title = _bersihkan_judul_awal(chat_req.message)
            new_session = create_chat_session(profile["username"], title=initial_title, oidc_sub=oidc_sub)
            if new_session:
                active_session_id = new_session["session_id"]

        chat_req.session_id = active_session_id
        if active_session_id:
            # Lampiran disimpan bersama pesan pengguna agar tetap tampil setelah
            # halaman dimuat ulang, dan diikat ke sesinya.
            attachments_str = ""
            if chat_req.attachment_ids:
                ids = chat_req.attachment_ids[:MAX_ATTACHMENTS_PER_MESSAGE]
                chat_req.attachment_ids = ids
                attach_uploads_to_session(ids, profile["username"], active_session_id)
                # Simpan metadata lengkap agar antarmuka tidak perlu memanggil
                # API tambahan hanya untuk menampilkan nama berkasnya.
                attachments_str = json.dumps([
                    {
                        "upload_id": item["upload_id"],
                        "filename": item["filename"],
                        "kind": item["kind"],
                        "content_type": item["content_type"],
                    }
                    for item in load_uploads(ids, profile["username"])
                ])
            user_message_id = add_chat_message(
                active_session_id, "user", chat_req.message, attachments=attachments_str
            )
            if on_session:
                try:
                    await on_session({
                        "session_id": active_session_id,
                        "title": initial_title,
                        "user_message_id": user_message_id,
                    })
                except Exception:
                    pass

    # Sumber riwayat percakapan.
    #
    # Untuk user yang login, riwayat SELALU diambil dari database dan riwayat
    # yang dikirim klien diabaikan. Sebelumnya browser yang menentukan berapa
    # banyak riwayat ikut dikirim ke model — artinya biaya token dikendalikan
    # dari sisi klien, dan dapat dibengkakkan dengan sengaja.
    #
    # Tamu tidak punya sesi tersimpan, sehingga riwayatnya memang harus datang
    # dari klien; besarnya tetap dibatasi anggaran token di dalam agen.
    if active_session_id:
        raw_msgs = get_chat_messages(
            active_session_id,
            oidc_sub=oidc_sub,
            limit=settings.history_max_messages,
        )
        chat_req.history = [
            {
                "role": "assistant" if m["role"] in ("ai", "assistant") else "user",
                "content": m["content"],
            }
            # Pesan terakhir adalah prompt yang baru saja disimpan di atas.
            for m in raw_msgs[:-1]
        ]
        logger.info(
            f"Riwayat sesi {active_session_id}: {len(chat_req.history)} pesan diambil dari database."
        )

    call_kwargs = {
        "username": user["username"],
        "on_progress": on_progress,
        "on_token": on_token,
    }
    div_to_pass = user_division if not is_guest else None
    job_level_to_pass = user_job_level if not is_guest else "staff"
    try:
        import inspect
        sig = inspect.signature(process_chat)
        if "division_code" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            call_kwargs["division_code"] = div_to_pass
        if "job_level" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            call_kwargs["job_level"] = job_level_to_pass
        if "oidc_sub" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            call_kwargs["oidc_sub"] = oidc_sub
    except (ValueError, TypeError):
        pass

    response = await process_chat(
        chat_req,
        user_roles if not is_guest else user_role,
        user_persona,
        **call_kwargs,
    )

    # Pencatatan pemakaian.
    #
    # Bila provider melaporkan jumlah token, angka itu yang dipakai. Bila tidak,
    # jumlahnya diperkirakan dari panjang teks agar kuota tetap dapat ditegakkan
    # — tanpa itu, batas apa pun tidak akan pernah tercapai pada provider yang
    # diam. Perkiraan ditandai supaya tidak disajikan seolah-olah hasil ukur.
    if not is_guest:
        pakai = response.usage
        if pakai and pakai.total_tokens:
            record_token_usage(
                oidc_sub, pakai.prompt_tokens or 0, pakai.completion_tokens or 0,
                estimated=pakai.estimated,
            )
        else:
            from conversation import estimate_tokens
            masuk = estimate_tokens(chat_req.message or "")
            for m in (chat_req.history or []):
                masuk += estimate_tokens(m.get("content") if isinstance(m, dict) else "")
            keluar = estimate_tokens(response.reply or "")
            record_token_usage(oidc_sub, masuk, keluar, estimated=True)
            if response.usage is None:
                response.usage = UsageStats()
            response.usage.prompt_tokens = masuk
            response.usage.completion_tokens = keluar
            response.usage.total_tokens = masuk + keluar
            response.usage.estimated = True

        response.quota = status_kuota(oidc_sub, user_roles)

    if not is_guest and active_session_id:
        sources_str = json.dumps([s.model_dump() for s in response.sources]) if response.sources else ""
        # Metadata berkas dan usage ikut disimpan agar tombol unduh serta rincian
        # token tetap tersedia setelah halaman dimuat ulang.
        artifacts_str = json.dumps([a.model_dump() for a in response.artifacts]) if response.artifacts else ""
        usage_str = json.dumps(response.usage.model_dump()) if response.usage else ""

        # Ringkas judul percakapan jika ini giliran respons AI pertama pada sesi
        summary_title = None
        has_prior_ai = any(m.get("role") in ("ai", "assistant") for m in (chat_req.history or []))
        if not has_prior_ai:
            try:
                from agent import generate_chat_title_summary
                summary_title = await generate_chat_title_summary(chat_req.message, response.reply)
            except Exception as e:
                logger.warning(f"Gagal generate summary title: {e}")

        msg_id = add_chat_message(
            active_session_id,
            "ai",
            response.reply,
            sources_str,
            artifacts_str,
            usage=usage_str,
            summary_title=summary_title,
        )
        response.message_id = msg_id
        if summary_title:
            response.session_title = summary_title

    response.session_id = active_session_id
    response.user_message_id = user_message_id
    return response


@app.post("/api/chat", response_model=ChatResponse)
async def chat_endpoint(
    request: Request,
    chat_req: ChatRequest,
    user: dict = Depends(get_current_user_optional),
):
    """Endpoint utama untuk memproses chat dari user."""
    return await _run_chat(request, chat_req, user)


class MessageFeedbackRequest(BaseModel):
    feedback: Optional[str] = None  # 'like', 'dislike', or None


@app.post("/api/messages/{message_id}/feedback")
async def message_feedback_endpoint(
    message_id: int,
    req: MessageFeedbackRequest,
    user: dict = Depends(get_current_user_optional),
):
    """Menyimpan feedback rating ('like' / 'dislike' / null) dari pengguna untuk pesan AI."""
    if req.feedback not in (None, "", "like", "dislike"):
        raise HTTPException(status_code=400, detail="Feedback harus bernilai 'like', 'dislike', atau null.")
    fb_val = req.feedback if req.feedback in ("like", "dislike") else None
    oidc_sub = None if user.get("is_guest") else _subjek_riwayat(user)
    ok = update_message_feedback(message_id, fb_val, oidc_sub=oidc_sub)
    return {"success": ok, "message_id": message_id, "feedback": fb_val}


@app.post("/api/uploads")
async def upload_attachment(
    file: UploadFile = File(...),
    session_id: str = Form(None),
    user: dict = Depends(get_current_user),
):
    """Unggah satu gambar atau dokumen sebagai konteks percakapan.

    Teks dokumen diekstraksi di sini, sekali, supaya giliran percakapan
    berikutnya tidak perlu memproses ulang berkas yang sama.
    """
    data = await file.read()
    try:
        return store_upload(
            owner=user["username"],
            filename=file.filename or "berkas",
            declared_type=file.content_type or "",
            data=data,
            session_id=session_id,
        )
    except UploadRejected as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/uploads/{upload_id}")
async def get_attachment(upload_id: str, user: dict = Depends(get_current_user)):
    """Tampilkan/unduh lampiran; hanya dapat diakses pemiliknya."""
    item = load_upload_file(upload_id, user["username"])
    if not item:
        raise HTTPException(status_code=404, detail="Lampiran tidak ditemukan atau sudah kedaluwarsa.")

    disposition = "inline" if item["kind"] == "image" else "attachment"
    return Response(
        content=item["data"],
        media_type=item["content_type"],
        headers={"Content-Disposition": f'{disposition}; filename="{item["filename"]}"'},
    )


@app.get("/api/artifacts/{artifact_id}")
async def download_artifact(artifact_id: str, user: dict = Depends(get_current_user_optional)):
    """Unduh berkas (Excel/CSV) yang dihasilkan asisten.

    Berkas dapat memuat data SAP, sehingga hanya dapat diambil oleh akun yang
    memintanya dan hanya selama masa berlaku singkat.
    """
    item = get_artifact(artifact_id, owner=user["username"])
    if not item:
        raise HTTPException(status_code=404, detail="Berkas tidak ditemukan atau sudah kedaluwarsa.")

    return Response(
        content=item["data"],
        media_type=item["content_type"],
        headers={"Content-Disposition": f'attachment; filename="{item["filename"]}"'},
    )


# ---------------------------------------------------------------------------
# Scheduled Tasks Endpoints (Peringatan & Rekap Terjadwal)
# ---------------------------------------------------------------------------

@app.get("/api/scheduled-tasks")
async def get_scheduled_tasks_endpoint(user: dict = Depends(get_current_user)):
    """Mengambil daftar tugas pemantauan terjadwal milik user."""
    username = user.get("username")
    roles = user.get("roles") or [user.get("role", "")]
    is_admin = "admin" in roles or user.get("role") == "admin"
    tasks = database.list_scheduled_tasks(user_id=None if is_admin else username)
    return {"tasks": tasks}


@app.post("/api/scheduled-tasks")
async def create_scheduled_task_endpoint(req: ScheduledTaskCreate, user: dict = Depends(get_current_user)):
    """Membuat tugas pemantauan baru."""
    username = user.get("username")
    task = database.create_scheduled_task(
        user_id=username,
        title=req.title,
        prompt=req.prompt,
        cron_expression=req.cron_expression,
        email_to=req.email_to,
        is_active=req.is_active,
    )
    return {"task": task}


@app.put("/api/scheduled-tasks/{task_id}")
async def update_scheduled_task_endpoint(task_id: str, req: ScheduledTaskUpdate, user: dict = Depends(get_current_user)):
    """Memperbarui konfigurasi tugas pemantauan."""
    task = database.get_scheduled_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Tugas terjadwal tidak ditemukan")
    username = user.get("username")
    roles = user.get("roles") or [user.get("role", "")]
    if task["user_id"] != username and "admin" not in roles:
        raise HTTPException(status_code=403, detail="Akses ditolak")

    fields = {k: v for k, v in req.model_dump().items() if v is not None}
    updated = database.update_scheduled_task(task_id, **fields)
    return {"task": updated}


@app.delete("/api/scheduled-tasks/{task_id}")
async def delete_scheduled_task_endpoint(task_id: str, user: dict = Depends(get_current_user)):
    """Menghapus tugas pemantauan terjadwal."""
    task = database.get_scheduled_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Tugas terjadwal tidak ditemukan")
    username = user.get("username")
    roles = user.get("roles") or [user.get("role", "")]
    if task["user_id"] != username and "admin" not in roles:
        raise HTTPException(status_code=403, detail="Akses ditolak")

    success = database.delete_scheduled_task(task_id)
    return {"success": success}


@app.post("/api/scheduled-tasks/{task_id}/run")
async def run_scheduled_task_endpoint(task_id: str, user: dict = Depends(get_current_user)):
    """Menjalankan tugas pemantauan segera di latar belakang secara on-demand."""
    task = database.get_scheduled_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Tugas terjadwal tidak ditemukan")
    username = user.get("username")
    roles = user.get("roles") or [user.get("role", "")]
    if task["user_id"] != username and "admin" not in roles:
        raise HTTPException(status_code=403, detail="Akses ditolak")

    import uuid
    from scheduler import execute_task

    lease_owner = f"manual_{uuid.uuid4().hex[:12]}"
    claimed_task = database.claim_scheduled_task(task_id, lease_owner, allow_inactive=True)
    if not claimed_task:
        raise HTTPException(
            status_code=409,
            detail="Tugas terjadwal sedang berjalan atau terkunci oleh worker lain"
        )

    asyncio.create_task(execute_task(claimed_task, lease_owner))
    return {"message": "Pemantauan sedang dijalankan di latar belakang"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
