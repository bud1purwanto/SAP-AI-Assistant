import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle, ArrowDown, ArrowUpRight, Bell, BookOpen, Bot, Building2, Calendar, Check, ChevronDown, ChevronRight, Code, Cpu, Database, FileSpreadsheet, Globe, Laptop, Layers, LayoutDashboard, Loader2, Lock, LogIn, LogOut, Mail, Menu, MessageSquare, Monitor, Moon, MoreVertical, Package, Pencil, Plus, RefreshCw, Search, Server, Settings, ShieldAlert, ShieldCheck, Sparkles, Sun, Trash2, TrendingUp, X, Zap,
} from 'lucide-react';

import AdminDashboard from './AdminDashboard';
import ChatInput from './ChatInput';
import ChatMessage from './ChatMessage';
import CommandPalette from './CommandPalette';
import ConfirmModal from './ConfirmModal';
import LoginModal from './LoginModal';
import SettingsModal from './SettingsModal';
import ScheduledTasksModal from './ScheduledTasksModal';
import QuotaBanner, { QuotaChip } from './QuotaBanner';
import SidePanel from './SidePanel';
import RequestAccessModal from './RequestAccessModal';
import ThinkingIndicator from './ThinkingIndicator';
import DashboardHome from './DashboardHome';
import ChatStarterHero from './ChatStarterHero';
import { useTheme } from '../hooks/useTheme';
import { useCompactLandscape } from '../hooks/useViewport';
import { useLanguage } from '../hooks/useLanguage';
import { useMcpAccessRequests } from '../hooks/useMcpAccess';
import { useTypewriterStream } from '../hooks/useTypewriterStream';
import { useTextToSpeech } from '../hooks/useTextToSpeech';
import {
  api, ApiError, chatWithProgress, clearSession, getStoredUser, saveSession, setUnauthorizedHandler,
} from '../lib/api';
import { formatRoleLabel, getRoleBadgeStyle, getRoleLabel, getUserInitials } from '../lib/roles';
import { keepaliveManager } from '../lib/backgroundKeepalive';

const GUEST_USER = { username: 'Guest', role: 'guest' };

const getUserRoleLabel = (role, isEn = false) => {
  const roleCode = Array.isArray(role) ? role[0] : role;
  return getRoleLabel(roleCode, isEn);
};

const THEME_ICON = { light: Sun, dark: Moon };

const SUGGESTION_ICONS = {
  Layers,
  Search,
  FileSpreadsheet,
  Code,
  Database,
  Package,
  TrendingUp,
  Zap,
  Shield: ShieldCheck,
  Cpu,
};

const groupSessionsByDate = (sessionsList, t) => {
  const groups = {
    today: [],
    yesterday: [],
    last7Days: [],
    older: [],
  };

  const now = new Date();
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startOfYesterday = startOfToday - 86400000;
  const startOf7Days = startOfToday - 86400000 * 7;

  sessionsList.forEach((s) => {
    const rawDate = s.updated_at || s.created_at;
    const sessionTime = rawDate ? new Date(rawDate).getTime() : 0;

    if (sessionTime >= startOfToday) {
      groups.today.push(s);
    } else if (sessionTime >= startOfYesterday) {
      groups.yesterday.push(s);
    } else if (sessionTime >= startOf7Days) {
      groups.last7Days.push(s);
    } else {
      groups.older.push(s);
    }
  });

  return [
    { label: t('sidebar.today'), items: groups.today },
    { label: t('sidebar.yesterday'), items: groups.yesterday },
    { label: t('sidebar.previous7Days'), items: groups.last7Days },
    { label: t('sidebar.older'), items: groups.older },
  ].filter((g) => g.items.length > 0);
};

/**
 * Selama jawaban mengalir, blok ```sap-artifact masih berupa spesifikasi mentah
 * yang baru diubah menjadi berkas di akhir. Menampilkannya hanya membingungkan,
 * jadi bagian itu dipotong sampai jawabannya selesai.
 */
const hidePendingArtifact = (text) => {
  const marker = text.indexOf('```sap-artifact');
  return marker === -1 ? text : text.slice(0, marker).trimEnd();
};

const aliasOf = (srv) => srv?.alias || srv?.aliases?.[0] || srv?.name?.toLowerCase()?.replace(/\s+/g, '-') || srv?.sid?.toLowerCase() || 'default';
const SAP_SERVER_STORAGE_KEY = 'sap_ai_active_server';
const CONNECTOR_CONFIG_STORAGE_KEY = 'mcp_user_connectors_config_v1';
const DRAFT_SESSION_KEY = '__draft_new_session__';

const ChatLayout = () => {
  const { t, language, setLanguage, isEn } = useLanguage();
  const [user, setUser] = useState(() => getStoredUser() || GUEST_USER);
  const isGuest = user.role === 'guest';

  // Menyimpan riwayat pesan per session id agar independen & multi-chat
  const [messagesMap, setMessagesMap] = useState(() => ({
    [DRAFT_SESSION_KEY]: [],
  }));

  // Status loading, progress, checkpoint langkah, error, dan controller per session
  const [sessionLoadingMap, setSessionLoadingMap] = useState({});
  const [sessionProgressMap, setSessionProgressMap] = useState({});
  const [sessionStepsMap, setSessionStepsMap] = useState({});
  const sessionStepsRef = useRef({});
  // Aliran teks jawaban halus dengan efek ketikan adaptif (typewriter stream)
  const {
    streamMap: sessionStreamMap,
    appendToken,
    flushAndFinish,
    abortStream,
    resetStream,
  } = useTypewriterStream();
  const [sessionQuery, setSessionQuery] = useState('');
  const [searchResults, setSearchResults] = useState(null);
  const [isSearching, setIsSearching] = useState(false);
  const [sessionErrorMap, setSessionErrorMap] = useState({});
  const abortControllersRef = useRef({});
  const isStreamActiveRef = useRef({});
  const lastStreamActivityRef = useRef({});
  const recoveringSessionsRef = useRef({});
  const recoverBackgroundRef = useRef(null);

  const [sessions, setSessions] = useState([]);
  const [currentSessionId, setCurrentSessionId] = useState(() => {
    try {
      const urlSid = new URLSearchParams(window.location.search).get('c');
      if (urlSid) return urlSid;
      return sessionStorage.getItem('sap_assistant_active_session') || null;
    } catch {
      return null;
    }
  });
  const currentSessionIdRef = useRef(currentSessionId);
  const [loadingSessionId, setLoadingSessionId] = useState(null);
  const [isSessionsLoading, setIsSessionsLoading] = useState(false);

  // Sinkronkan currentSessionId ke ref, sessionStorage, dan URL (?c=...) agar Refresh (F5) tidak kehilangan chat aktif
  useEffect(() => {
    currentSessionIdRef.current = currentSessionId;
    try {
      if (currentSessionId) {
        sessionStorage.setItem('sap_assistant_active_session', currentSessionId);
      } else {
        sessionStorage.removeItem('sap_assistant_active_session');
      }
      const url = new URL(window.location.href);
      if (currentSessionId) {
        url.searchParams.set('c', currentSessionId);
      } else {
        url.searchParams.delete('c');
      }
      window.history.replaceState({}, '', url.toString());
    } catch {}
  }, [currentSessionId]);
  const [error, setError] = useState(null);
  const [editingSessionId, setEditingSessionId] = useState(null);
  const [editingTitle, setEditingTitle] = useState('');
  const [activeServer, setActiveServer] = useState('');
  // Konfigurasi multi-konektor milik pengguna (self-service): konektor SAP / SQL /
  // RAG / Email mana yang diaktifkan per sesi + target instance masing-masing.
  const [connectorConfig, setConnectorConfig] = useState(() => {
    try {
      const saved = JSON.parse(localStorage.getItem(CONNECTOR_CONFIG_STORAGE_KEY) || '{}');
      return {
        enabled: Array.isArray(saved.enabled) ? saved.enabled : ['sap', 'rag'],
        sapTarget: saved.sapTarget || null,
        sqlTarget: saved.sqlTarget || null,
      };
    } catch {
      return { enabled: ['sap', 'rag'], sapTarget: null, sqlTarget: null };
    }
  });
  const [mcpStatus, setMcpStatus] = useState(null);
  const {
    targets: mcpAccessTargets,
    refresh: refreshMcpAccessTargets,
    lookupTarget: lookupMcpAccessTarget,
    submitRequest: submitMcpAccessRequest,
  } = useMcpAccessRequests(!isGuest);
  const [accessRequestModal, setAccessRequestModal] = useState({ isOpen: false, target: null });
  const [sapSubServers, setSapSubServers] = useState([]);
  const [sqlSubServers, setSqlSubServers] = useState([]);
  const connectorAccess = useCallback((connectorId) => {
    const serverTargets = connectorId === 'sql' ? sqlSubServers
      : connectorId === 'sap' ? sapSubServers : [];
    const accessTargets = serverTargets.length > 0
      ? serverTargets.map((server) => lookupMcpAccessTarget(server)).filter(Boolean)
      : mcpAccessTargets.filter((entry) => {
        const serverType = String(entry.serverType || '').toLowerCase();
        const resourceKey = String(entry.resourceKey || entry.resource_key || '').toLowerCase();
        return serverType === connectorId || resourceKey.startsWith(`${connectorId}:`);
      });
    return {
      approvedTarget: accessTargets.find((entry) => entry.accessState === 'approved'),
      requestableTarget: accessTargets.find((entry) => entry.canRequest) || accessTargets[0],
    };
  }, [sapSubServers, sqlSubServers, mcpAccessTargets, lookupMcpAccessTarget]);
  const [modesList, setModesList] = useState([]);
  const [chatModesEnabled, setChatModesEnabled] = useState(true);
  const [selectedMode, setSelectedMode] = useState(() => {
    try {
      return localStorage.getItem('sap_chat_mode') || '';
    } catch {
      return '';
    }
  });

  const [dynamicSuggestions, setDynamicSuggestions] = useState(null);
  const [isDynamicSuggestions, setIsDynamicSuggestions] = useState(false);
  const [isSuggestionsLoading, setIsSuggestionsLoading] = useState(false);

  const [activeTab, setActiveTab] = useState('dashboard'); // 'dashboard' | 'chat'
  const [isLoginModalOpen, setIsLoginModalOpen] = useState(() => {
    const stored = getStoredUser();
    return !stored || stored.role === 'guest' || stored.is_guest;
  });
  const [isSettingsOpen, setIsSettingsOpen] = useState(false);
  const [settingsTab, setSettingsTab] = useState('persona');
  const [sapCredentialIssue, setSapCredentialIssue] = useState(null);
  const [toast, setToast] = useState(null);
  const lastNotifiedConcurrentSessionIdRef = useRef('');

  const openSettings = useCallback((tab = 'persona') => {
    setSettingsTab(tab === 'sap' ? 'sapCreds' : tab);
    setIsSettingsOpen(true);
  }, []);

  const showToast = useCallback((message, type = 'info', options = {}) => {
    setToast({
      message,
      type,
      title: options?.title,
      badge: options?.badge,
      devices: options?.devices,
      action: options?.action,
      position: options?.position || 'top-center',
      duration: options?.duration || (type === 'warning' ? 9000 : 7000),
      id: Date.now(),
    });
  }, []);

  useEffect(() => {
    if (!toast) return;
    const dur = toast.duration || (toast.type === 'warning' ? 9000 : 7000);
    const timer = setTimeout(() => {
      setToast(null);
    }, dur);
    return () => clearTimeout(timer);
  }, [toast]);
  const [isScheduledTasksOpen, setIsScheduledTasksOpen] = useState(false);
  const [isAdminOpen, setIsAdminOpen] = useState(false);
  const [customLoginMsg, setCustomLoginMsg] = useState('');
  const [kickedModalInfo, setKickedModalInfo] = useState({ isOpen: false, reason: '' });
  const [isSidebarOpen, setIsSidebarOpen] = useState(false);
  // Isi panel samping (kode/dokumen panjang), null bila panel tertutup.
  const [isiPanel, setIsiPanel] = useState(null);
  const [kuota, setKuota] = useState(null);

  // State untuk konfirmasi popup logout & hapus percakapan
  const [confirmLogoutOpen, setConfirmLogoutOpen] = useState(false);
  const [deleteConfirmState, setDeleteConfirmState] = useState({
    isOpen: false,
    sessionId: null,
    title: '',
    isLoading: false,
  });

  // State dan ref untuk custom server selector dropdown
  const [isServerDropdownOpen, setIsServerDropdownOpen] = useState(false);
  const [activeDropdownTab, setActiveDropdownTab] = useState('sap'); // 'sap' | 'sql'
  const serverDropdownRef = useRef(null);

  useEffect(() => {
    const handleClickOutside = (event) => {
      if (serverDropdownRef.current && !serverDropdownRef.current.contains(event.target)) {
        setIsServerDropdownOpen(false);
      }
    };
    if (isServerDropdownOpen) {
      document.addEventListener('mousedown', handleClickOutside);
      document.addEventListener('touchstart', handleClickOutside);
    }
    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
      document.removeEventListener('touchstart', handleClickOutside);
    };
  }, [isServerDropdownOpen]);

  // State dan ref untuk user dropup menu di footer sidebar
  const [isUserMenuOpen, setIsUserMenuOpen] = useState(false);
  const userMenuRef = useRef(null);

  useEffect(() => {
    const handleClickOutsideUserMenu = (event) => {
      if (userMenuRef.current && !userMenuRef.current.contains(event.target)) {
        setIsUserMenuOpen(false);
      }
    };
    if (isUserMenuOpen) {
      document.addEventListener('mousedown', handleClickOutsideUserMenu);
      document.addEventListener('touchstart', handleClickOutsideUserMenu);
    }
    return () => {
      document.removeEventListener('mousedown', handleClickOutsideUserMenu);
      document.removeEventListener('touchstart', handleClickOutsideUserMenu);
    };
  }, [isUserMenuOpen]);

  // Tutup sidebar mobile otomatis saat admin panel dibuka
  useEffect(() => {
    if (isAdminOpen) {
      setIsSidebarOpen(false);
    }
  }, [isAdminOpen]);

  // Touch gesture listener untuk swipe buka/tutup sidebar di HP (mobile)
  useEffect(() => {
    let startX = 0;
    let startY = 0;
    let startTime = 0;

    const handleTouchStart = (e) => {
      if (e.touches.length !== 1) return;
      // Jangan ganggu input/textarea, blok kode horizontal, atau modal dialog
      if (e.target.closest('input, textarea, pre, code, table, [role="dialog"], .modal-panel')) {
        startX = 0;
        return;
      }
      startX = e.touches[0].clientX;
      startY = e.touches[0].clientY;
      startTime = Date.now();
    };

    const handleTouchEnd = (e) => {
      if (!startX) return;
      const touch = e.changedTouches[0];
      if (!touch) return;

      const deltaX = touch.clientX - startX;
      const deltaY = touch.clientY - startY;
      const elapsed = Date.now() - startTime;
      startX = 0;

      // Gerakan harus dominan horizontal dan cepat
      if (Math.abs(deltaX) < 45 || Math.abs(deltaX) <= Math.abs(deltaY) * 1.25) return;
      if (elapsed > 650) return;

      if (isSidebarOpen) {
        // Saat sidebar terbuka: swipe ke kiri untuk menutup kembali
        if (deltaX < -40) {
          setIsSidebarOpen(false);
        }
      } else {
        // Saat sidebar tertutup:
        // PENTING: Dilarang swipe untuk membuka sidebar jika:
        // 1. Sedang berada di tab Dashboard (activeTab === 'dashboard')
        // 2. Ada modal terbuka (Admin, Settings, Tasks, Login, Access Request, dll)
        if (activeTab === 'dashboard') return;
        if (isAdminOpen || isSettingsOpen || isScheduledTasksOpen || isLoginModalOpen || accessRequestModal?.isOpen) return;

        // Hanya swipe ke kanan (deltaX > 45) dari mode chat yang boleh memunculkan sidebar
        if (deltaX > 45) {
          setIsSidebarOpen(true);
        }
      }
    };

    window.addEventListener('touchstart', handleTouchStart, { passive: true });
    window.addEventListener('touchend', handleTouchEnd, { passive: true });

    return () => {
      window.removeEventListener('touchstart', handleTouchStart);
      window.removeEventListener('touchend', handleTouchEnd);
    };
  }, [isSidebarOpen, activeTab, isAdminOpen, isSettingsOpen, isScheduledTasksOpen, isLoginModalOpen, accessRequestModal?.isOpen]);

  const { theme, cycleTheme } = useTheme();
  // Ponsel dalam posisi landscape: lebarnya lolos breakpoint `md`, tetapi
  // tingginya tidak cukup untuk sidebar permanen — kembalikan ke mode drawer.
  const compactLandscape = useCompactLandscape();

  const messagesEndRef = useRef(null);
  const scrollContainerRef = useRef(null);
  const messagesContentRef = useRef(null);
  // Apakah pengguna sedang mengikuti di dasar percakapan.
  const mengikutiDasarRef = useRef(true);
  const [showScrollBottom, setShowScrollBottom] = useState(false);
  const [isCommandPaletteOpen, setIsCommandPaletteOpen] = useState(false);

  // Shortcut global Ctrl+K / ⌘K untuk Command Palette
  useEffect(() => {
    const onKeyDown = (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setIsCommandPaletteOpen((prev) => !prev);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  // Key aktif untuk session yang sedang dibuka
  const activeSessionKey = currentSessionId || DRAFT_SESSION_KEY;
  const currentMessages = messagesMap[activeSessionKey] || [];
  const isCurrentLoading = Boolean(sessionLoadingMap[activeSessionKey]);
  const currentStream = sessionStreamMap[activeSessionKey] || '';
  const currentProgress = sessionProgressMap[activeSessionKey] || null;
  const currentSteps = sessionStepsMap[activeSessionKey] || [];
  const currentSessionError = sessionErrorMap[activeSessionKey] || null;

  const recordProgressCheckpoint = useCallback((key, event) => {
    const now = Date.now();
    const normalizeLabel = (str) => String(str || '').replace(/[….]+$/, '').trim().toLowerCase();
    const prevList = sessionStepsRef.current[key] || [];

    if (!event) {
      sessionStepsRef.current[key] = [];
      setSessionStepsMap((prev) => ({ ...prev, [key]: [] }));
      return [];
    }

    // Inisialisasi checklist awal agar seluruh langkah utama langsung tampil dengan lingkaran menunggu (○)
    if (event.stage === '__init__') {
      const hasFiles = Boolean(event.hasAttachments);
      const seed = [
        {
          id: `${key}-init-connect`,
          stage: 'connecting',
          label: t('thinking.connecting'),
          server: '',
          startedAt: now,
          status: 'running',
        },
        ...(hasFiles ? [{
          id: `${key}-init-read`,
          stage: 'reading',
          label: t('thinking.reading'),
          server: '',
          startedAt: null,
          status: 'pending',
        }] : []),
        {
          id: `${key}-init-analyze`,
          stage: 'thinking',
          label: language === 'en' ? 'Analyzing question' : 'Menganalisis pertanyaan',
          server: '',
          startedAt: null,
          status: 'pending',
        },
        {
          id: `${key}-init-formulate`,
          stage: 'thinking',
          label: language === 'en' ? 'Formulating response' : 'Menyusun jawaban dari data',
          server: '',
          startedAt: null,
          status: 'pending',
        },
      ];
      sessionStepsRef.current[key] = seed;
      setSessionStepsMap((prev) => ({ ...prev, [key]: seed }));
      return seed;
    }

    if (event.stage === 'done') {
      const finalized = prevList
        .map((item) =>
          item.status === 'running'
            ? { ...item, status: 'done', durationMs: Math.max(100, now - (item.startedAt || now)) }
            : item,
        )
        .filter((item) => item.status === 'done');
      sessionStepsRef.current[key] = finalized;
      setSessionStepsMap((prev) => ({ ...prev, [key]: finalized }));
      return finalized;
    }

    const incomingLabel = (event.label || '').trim();
    const incomingNorm = normalizeLabel(incomingLabel);
    const incomingServer = (event.server || '').trim().toLowerCase();

    // 1. Jika event membawa rencana langkah (plan) dari backend, gabungkan dengan step yang sudah selesai
    let workingList = prevList;
    if (Array.isArray(event.plan) && event.plan.length > 0) {
      const completedSoFar = prevList
        .filter((item) => item.status === 'done' || item.status === 'running')
        .map((item) =>
          item.status === 'running'
            ? { ...item, status: 'done', durationMs: Math.max(100, now - (item.startedAt || now)) }
            : item,
        );
      const plannedPending = event.plan.map((p, idx) => ({
        id: p.id || `${key}-plan-${idx}`,
        stage: p.stage || 'thinking',
        label: (p.label || '').trim(),
        server: (p.server || '').trim().toLowerCase(),
        startedAt: null,
        status: 'pending',
      }));
      workingList = [...completedSoFar, ...plannedPending];
    }

    // 2. Cek apakah event ini identik dengan langkah yang sedang berjalan (abaikan elipsis '…'
    //    serta satukan stage 'connecting' agar tidak pernah muncul 2x meski teks ID/EN berbeda)
    const runningIdx = workingList.findIndex((item) => item.status === 'running');
    if (runningIdx !== -1) {
      const curr = workingList[runningIdx];
      const isSameConnecting = curr.stage === 'connecting' && event.stage === 'connecting';
      if (
        isSameConnecting ||
        (curr.stage === event.stage &&
          (curr.server || '').toLowerCase() === incomingServer &&
          (normalizeLabel(curr.label) === incomingNorm || !incomingNorm))
      ) {
        return workingList;
      }
    }

    // 3. Tandai langkah yang sebelumnya berjalan sebagai selesai (✓)
    const closedList = workingList.map((item) =>
      item.status === 'running'
        ? { ...item, status: 'done', durationMs: Math.max(100, now - (item.startedAt || now)) }
        : item,
    );

    // 4. Cari langkah pending yang cocok untuk dipromosikan in-place menjadi running
    let matchIdx = -1;
    if (event.stage === 'tool') {
      matchIdx = closedList.findIndex(
        (item) =>
          item.status === 'pending' &&
          item.stage === 'tool' &&
          ((item.server && item.server === incomingServer) || !item.server),
      );
    } else if (event.stage === 'thinking') {
      matchIdx = closedList.findIndex(
        (item) =>
          item.status === 'pending' &&
          item.stage === 'thinking' &&
          (normalizeLabel(item.label) === incomingNorm ||
            (event.step > 1 && normalizeLabel(item.label).includes('formul')) ||
            (event.step > 1 && normalizeLabel(item.label).includes('menyusun'))),
      );
      if (matchIdx === -1) {
        matchIdx = closedList.findIndex((item) => item.status === 'pending' && item.stage === 'thinking');
      }
    } else {
      matchIdx = closedList.findIndex((item) => item.status === 'pending' && item.stage === event.stage);
    }

    let nextList;
    if (matchIdx !== -1) {
      nextList = closedList.map((item, idx) =>
        idx === matchIdx
          ? {
              ...item,
              label: incomingLabel || item.label,
              server: incomingServer || item.server,
              step: event.step || item.step || 0,
              startedAt: now,
              status: 'running',
            }
          : item,
      );
    } else {
      // Tidak ada placeholder pending yang cocok (mis. pemanggilan tool ke-2 atau investigasi):
      // sisipkan tepat sebelum langkah pending pertama agar urutan tetap rapi di atas "Menyusun jawaban"
      const newStep = {
        id: `${key}-${now}-${closedList.length}`,
        stage: event.stage,
        label: incomingLabel,
        server: incomingServer,
        step: event.step || 0,
        startedAt: now,
        status: 'running',
      };
      const firstPendingIdx = closedList.findIndex((item) => item.status === 'pending');
      if (firstPendingIdx !== -1) {
        nextList = [
          ...closedList.slice(0, firstPendingIdx),
          newStep,
          ...closedList.slice(firstPendingIdx),
        ];
      } else {
        nextList = [...closedList, newStep];
      }
    }

    sessionStepsRef.current[key] = nextList;
    setSessionStepsMap((prev) => ({ ...prev, [key]: nextList }));
    return nextList;
  }, [language, t]);

  // Text-to-Speech (TTS) untuk mendengarkan jawaban asisten
  const tts = useTextToSpeech({ language });

  useEffect(() => {
    tts.stop();
  }, [activeSessionKey]);

  // Identitas fungsi ini dijaga tetap sama: ia mengalir sampai ke peta
  // komponen markdown, dan perubahan identitasnya akan memicu render ulang
  // seluruh isi pesan pada tiap render.
  const bukaPanel = useCallback((isi) => setIsiPanel(isi), []);
  const tutupPanel = useCallback(() => setIsiPanel(null), []);

  const scrollToBottom = useCallback((smooth = true) => {
    messagesEndRef.current?.scrollIntoView({ behavior: smooth ? 'smooth' : 'auto', block: 'end' });
  }, []);

  /** Pengguna dianggap "mengikuti" jawaban bila posisinya dekat dasar. */
  const isNearBottom = useCallback(() => {
    const el = scrollContainerRef.current;
    if (!el) return true;
    return el.scrollHeight - el.scrollTop - el.clientHeight < 120;
  }, []);

  const handleChatScroll = useCallback(() => {
    const near = isNearBottom();
    mengikutiDasarRef.current = near;
    setShowScrollBottom(!near && currentMessages.length > 0);
  }, [isNearBottom, currentMessages.length]);

  useEffect(() => {
    setShowScrollBottom(!isNearBottom() && currentMessages.length > 0);
  }, [activeSessionKey, currentMessages.length, isNearBottom]);

  const activeConnectorChips = useMemo(() => {
    const enabled = Array.isArray(connectorConfig?.enabled) ? connectorConfig.enabled : [];
    const chips = [];
    if (enabled.includes('sap')) {
      const target = connectorConfig?.sapTarget || (activeServer.startsWith('sap:') ? activeServer.slice(4) : '');
      chips.push({ id: 'sap', label: target ? `SAP (${target})` : 'SAP' });
    }
    if (enabled.includes('sql')) {
      const target = connectorConfig?.sqlTarget || (activeServer.startsWith('sql:') ? activeServer.slice(4) : '');
      chips.push({ id: 'sql', label: target ? `SQL (${target})` : 'SQL' });
    }
    if (enabled.includes('email')) {
      chips.push({ id: 'email', label: 'Email' });
    }
    if (enabled.includes('rag')) {
      chips.push({ id: 'rag', label: 'SOP' });
    }
    return chips;
  }, [connectorConfig, activeServer]);

  const fetchServers = useCallback(async () => {
    try {
      const data = await api.mcpServers();
      setMcpStatus(data);
      const subs = Array.isArray(data?.sap?.sub_servers) ? data.sap.sub_servers : [];
      setSapSubServers(subs);
      const sqlSubs = Array.isArray(data?.sql?.sub_servers) ? data.sql.sub_servers : [];
      setSqlSubServers(sqlSubs);

      setActiveServer((prevActive) => {
        // Jika belum ada server yang dipilih, default tetap kosong ('Select Server')
        if (!prevActive) {
          return '';
        }
        const isSql = prevActive.startsWith('sql:');
        const alias = prevActive.includes(':') ? prevActive.split(':')[1] : prevActive;
        const exists = isSql
          ? sqlSubs.some((s) => aliasOf(s) === alias || s.name === alias)
          : subs.some((s) => aliasOf(s) === alias);

        if (exists) {
          return prevActive;
        }

        // Jika server tersimpan sebelumnya sudah tidak ada lagi
        localStorage.removeItem(SAP_SERVER_STORAGE_KEY);
        return '';
      });
    } catch (e) {
      console.error('Gagal mengambil data server MCP:', e);
    }
  }, []);

  const fetchModes = useCallback(async () => {
    try {
      const data = await api.getModes();
      const isMasterEnabled = data?.chat_modes_enabled !== false;
      setChatModesEnabled(isMasterEnabled);
      const list = data?.modes || [];
      setModesList(list);
      setSelectedMode((current) => {
        const availableModes = list.filter((m) => m.available);
        if (availableModes.length === 0) return '';
        const found = availableModes.find((m) => m.code === current);
        if (found) return current;
        const def = availableModes.find((m) => m.is_default) || availableModes[0];
        return def?.code || '';
      });
    } catch (e) {
      console.error('Gagal memuat mode percakapan:', e);
    }
  }, []);

  const handleServerChange = (newServer) => {
    setActiveServer(newServer || '');
    try {
      if (newServer) {
        localStorage.setItem(SAP_SERVER_STORAGE_KEY, newServer);
      } else {
        localStorage.removeItem(SAP_SERVER_STORAGE_KEY);
      }
    } catch (e) {
      console.error('Gagal menyimpan target server ke localStorage:', e);
    }
    if (!newServer) {
      setConnectorConfig((prev) => {
        const next = { ...prev, sapTarget: null, sqlTarget: null };
        try {
          localStorage.setItem(CONNECTOR_CONFIG_STORAGE_KEY, JSON.stringify(next));
        } catch {}
        return next;
      });
      return;
    }
    const [system, target] = newServer.split(':', 2);
    if ((system === 'sap' || system === 'sql') && target) {
      setConnectorConfig((prev) => {
        const next = {
          ...prev,
          [system === 'sap' ? 'sapTarget' : 'sqlTarget']: target,
        };
        try {
          localStorage.setItem(CONNECTOR_CONFIG_STORAGE_KEY, JSON.stringify(next));
        } catch {}
        return next;
      });
    }
  };

  const handleConnectorToggle = (connectorId) => {
    setConnectorConfig((prev) => {
      const isCurrentlyEnabled = prev.enabled.includes(connectorId);
      const nextEnabled = isCurrentlyEnabled
        ? prev.enabled.filter((id) => id !== connectorId)
        : [...prev.enabled, connectorId];
      // Minimal 1 konektor harus aktif agar model tidak kosong
      const finalEnabled = nextEnabled.length > 0 ? nextEnabled : [connectorId];
      const nextConfig = { ...prev, enabled: finalEnabled };
      try {
        localStorage.setItem(CONNECTOR_CONFIG_STORAGE_KEY, JSON.stringify(nextConfig));
      } catch (e) {
        console.error('Gagal menyimpan konfigurasi konektor MCP:', e);
      }
      return nextConfig;
    });
  };

  // --- Fungsi sentral reset tampilan & sesi ke Beranda (Home) secara bersih ---
  const resetToHome = useCallback((clearAuth = true) => {
    if (clearAuth) setUser(GUEST_USER);
    setActiveTab('dashboard');
    setSessions([]);
    setCurrentSessionId(null);
    setMessagesMap({ [DRAFT_SESSION_KEY]: [] });
    setSessionLoadingMap({});
    setSessionProgressMap({});
    setSessionErrorMap({});
    setIsAdminOpen(false);
    setIsSettingsOpen(false);
    setIsScheduledTasksOpen(false);
    setIsiPanel(null);
    setIsSidebarOpen(false);
    setIsUserMenuOpen(false);
    setError(null);
    if (clearAuth) clearSession();
    try {
      window.history.replaceState(null, '', '/');
    } catch {}
  }, []);

  // --- Sesi berakhir di sisi server: kembalikan UI ke mode tamu & pastikan kembali ke Home ---
  useEffect(() => {
    setUnauthorizedHandler((reason, code) => {
      setUser(GUEST_USER);
      resetToHome();
      fetchServers();
      fetchModes();

      if (code === 'SESSION_KICKED' || (reason && (reason.includes('perangkat lain') || reason.includes('Administrator') || reason.includes('diputuskan')))) {
        setKickedModalInfo({
          isOpen: true,
          reason: reason || t('kicked.modalDesc'),
        });
      } else {
        setCustomLoginMsg(reason || t('login.sessionExpired'));
        setIsLoginModalOpen(true);
      }
    });
    return () => setUnauthorizedHandler(null);
  }, [t, fetchServers, fetchModes, resetToHome]);

  // --- Heartbeat pemantauan sesi & aktivitas real-time ---
  useEffect(() => {
    if (isGuest) return undefined;

    const pingHeartbeat = async () => {
      let currentAction = 'Membuka Percakapan Chat';
      if (isCurrentLoading) currentAction = 'Sedang Menulis / Prompting AI';
      else if (isAdminOpen) currentAction = 'Membuka Dashboard Admin';
      else if (isSettingsOpen) currentAction = 'Membuka Pengaturan Akun';
      else if (isScheduledTasksOpen) currentAction = 'Membuka Tugas Terjadwal';
      else if (isiPanel) currentAction = 'Membaca Panel Dokumen / Kode';

      try {
        const res = await api.heartbeat({
          current_action: currentAction,
          current_path: window.location.pathname || '/',
          is_idle: document.hidden,
        });
        if (res?.new_concurrent_login && res?.new_session_id && res.new_session_id !== lastNotifiedConcurrentSessionIdRef.current) {
          lastNotifiedConcurrentSessionIdRef.current = res.new_session_id;
          const devName = res.new_device_name || (isEn ? 'Another Device' : 'Perangkat Lain');
          showToast(
            t('login.concurrentNoticeNewDevice', { device: devName }),
            'warning',
            {
              title: t('login.concurrentNoticeTitle'),
              badge: t('login.concurrentNoticeBadge'),
              devices: [devName],
              position: 'top-center',
              duration: 9000,
              action: (user?.role === 'superadmin' || (user?.roles || []).includes('superadmin')) ? {
                label: t('login.concurrentReview'),
                onClick: () => {
                  setIsAdminOpen(true);
                }
              } : undefined
            }
          );
        }
      } catch {
        // Jika 401 SESSION_KICKED, apiFetch sudah otomatis memanggil setUnauthorizedHandler
      }
    };

    pingHeartbeat();
    const interval = setInterval(pingHeartbeat, 10000); // 10 detik agar deteksi kick lebih responsif

    const handleFocus = () => {
      if (!document.hidden) {
        pingHeartbeat();
      }
    };
    window.addEventListener('focus', handleFocus);
    document.addEventListener('visibilitychange', handleFocus);

    return () => {
      clearInterval(interval);
      window.removeEventListener('focus', handleFocus);
      document.removeEventListener('visibilitychange', handleFocus);
    };
  }, [isGuest, isCurrentLoading, isAdminOpen, isSettingsOpen, isScheduledTasksOpen, isiPanel]);

  useEffect(() => {
    fetchServers();
    fetchModes();
  }, [fetchServers, fetchModes]);

  // Sinkronkan sesi aktif dengan backend saat aplikasi dibuka
  useEffect(() => {
    let active = true;
    api.authSession()
      .then((profile) => {
        if (!active) return;
        if (profile && !profile.is_guest && profile.authenticated !== false) {
          saveSession(profile);
          setUser(profile);
          setActiveTab('dashboard');
          setIsLoginModalOpen(false);
          api.quotaSaya().then(setKuota).catch(() => setKuota(null));
        } else {
          clearSession();
          setUser(GUEST_USER);
          setActiveTab('dashboard');
          setIsLoginModalOpen(true);
        }
      })
      .catch(() => {
        /* Bila gagal atau unauthenticated dari backend, bersihkan sesi lokal dan tampilkan login modal */
        if (!active) return;
        clearSession();
        setUser(GUEST_USER);
        setActiveTab('dashboard');
        setIsLoginModalOpen(true);
      });
    return () => { active = false; };
  }, []);

  // Perbarui kuota dan mode saat profil pengguna berubah
  useEffect(() => {
    fetchModes();
    fetchServers();
    if (isGuest) return;
    api.quotaSaya().then(setKuota).catch(() => setKuota(null));
  }, [user?.username, isGuest, fetchServers, fetchModes]);
  useEffect(() => {
    scrollToBottom(true);
  }, [currentMessages, isCurrentLoading, scrollToBottom]);

  // Jawaban yang mengalir menggeser layar hanya bila pengguna memang sedang
  // mengikuti di dasar — kalau ia menggulir ke atas untuk membaca ulang,
  // jangan ditarik kembali. Tanpa animasi agar tidak tersendat per token.
  useEffect(() => {
    if (currentStream && isNearBottom()) scrollToBottom(false);
  }, [currentStream, isNearBottom, scrollToBottom]);

  /**
   * Pertahankan posisi di dasar ketika tinggi isi bertambah SETELAH digulir.
   *
   * Sebagian isi baru selesai digambar beberapa saat setelah pesan tampil —
   * diagram Mermaid yang paling terasa, karena menambah ratusan piksel. Saat
   * membuka percakapan lama, layar sudah terlanjur digulir ke dasar yang lama,
   * lalu diagramnya muncul dan mendorong pesan terakhir ke bawah layar.
   *
   * Penarikan hanya dilakukan bila pengguna memang sedang berada di dasar;
   * bila ia menggulir ke atas untuk membaca ulang, posisinya dibiarkan.
   */
  useEffect(() => {
    const wadah = scrollContainerRef.current;
    const isi = messagesContentRef.current;
    if (!wadah || !isi || typeof ResizeObserver === 'undefined') return undefined;

    const catatPosisi = () => { mengikutiDasarRef.current = isNearBottom(); };
    wadah.addEventListener('scroll', catatPosisi, { passive: true });

    const pengamat = new ResizeObserver(() => {
      if (mengikutiDasarRef.current) scrollToBottom(false);
    });
    pengamat.observe(isi);

    return () => {
      wadah.removeEventListener('scroll', catatPosisi);
      pengamat.disconnect();
    };
  }, [isNearBottom, scrollToBottom]);

  // Membuka percakapan lain berarti mulai membaca dari dasarnya lagi.
  useEffect(() => {
    mengikutiDasarRef.current = true;
  }, [activeSessionKey]);

  // Pencarian riwayat. Ditunda sesaat supaya tidak memanggil server pada
  // setiap ketukan tombol, dan hasil yang basi diabaikan bila kata kuncinya
  // sudah berubah sebelum jawabannya tiba.
  useEffect(() => {
    const term = sessionQuery.trim();
    if (isGuest || term.length < 2) {
      setSearchResults(null);
      setIsSearching(false);
      return undefined;
    }

    let cancelled = false;
    setIsSearching(true);
    const timer = setTimeout(() => {
      api.searchSessions(term)
        .then((data) => { if (!cancelled) setSearchResults(data || []); })
        .catch(() => { if (!cancelled) setSearchResults([]); })
        .finally(() => { if (!cancelled) setIsSearching(false); });
    }, 250);

    return () => { cancelled = true; clearTimeout(timer); };
  }, [sessionQuery, isGuest]);

  /** Kolom sources/artifacts/usage disimpan sebagai JSON string di database. */
  const parseJsonObject = (raw) => {
    if (!raw) return null;
    try {
      const parsed = typeof raw === 'string' ? JSON.parse(raw) : raw;
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : null;
    } catch {
      return null;
    }
  };

  const parseJsonList = (raw) => {
    if (!raw) return [];
    try {
      const parsed = typeof raw === 'string' ? JSON.parse(raw) : raw;
      return Array.isArray(parsed) ? parsed : [];
    } catch {
      return [];
    }
  };

  const loadSession = useCallback(async (sessionId, { forceRefresh = false } = {}) => {
    if (!sessionId) return;
    setCurrentSessionId(sessionId);
    setActiveTab('chat');
    setIsSidebarOpen(false);
    setError(null);

    // Jika sesi ini sudah aktif streaming/recovering di tab ini dan pesannya sudah ada di cache,
    // langsung pindah tanpa re-fetch ke server agar tidak kedip atau load ulang!
    const hasCachedMessages = Array.isArray(messagesMap[sessionId]) && messagesMap[sessionId].length > 0;
    if (!forceRefresh && hasCachedMessages && (isStreamActiveRef.current[sessionId] || recoveringSessionsRef.current[sessionId])) {
      return;
    }

    if (!hasCachedMessages) {
      setLoadingSessionId(sessionId);
    }

    try {
      const data = await api.sessionMessages(sessionId);
      const formatted = !data || data.length === 0
        ? []
        : data.map((m) => ({
            id: m.id,
            role: m.role === 'user' ? 'user' : 'assistant',
            content: m.content,
            sources: parseJsonList(m.sources),
            artifacts: parseJsonList(m.artifacts),
            attachments: parseJsonList(m.attachments),
            usage: parseJsonObject(m.usage),
            feedback: m.feedback || null,
            created_at: m.created_at,
          }));

      setMessagesMap((prev) => {
        const existing = prev[sessionId] || [];
        const isSessLoading = Boolean(sessionLoadingMap[sessionId] || isStreamActiveRef.current[sessionId]);
        if (isSessLoading && existing.length > formatted.length) {
          return prev;
        }
        return { ...prev, [sessionId]: formatted };
      });

      // Seperti ChatGPT/Gemini: bila user membuka sesi (atau baru refresh / membuka ulang tab)
      // dan server masih memproses jawaban di background, langsung tampilkan progress live & tunggu hasil!
      if (!isGuest && !isStreamActiveRef.current[sessionId]) {
        api.sessionStatus(sessionId)
          .then((st) => {
            if (st?.running) {
              recoverBackgroundRef.current?.(sessionId);
            }
          })
          .catch(() => {});
      }
    } catch (err) {
      setError({ message: err.message, retry: () => loadSession(sessionId, { forceRefresh: true }) });
    } finally {
      setLoadingSessionId((prev) => (prev === sessionId ? null : prev));
    }
  }, [user?.username, isGuest, sessionLoadingMap, messagesMap]);

  const fetchSessions = useCallback(async (keepCurrentId = false, silent = false) => {
    if (isGuest) {
      setSessions([]);
      setIsSessionsLoading(false);
      setCurrentSessionId(null);
      setMessagesMap({ [DRAFT_SESSION_KEY]: [] });
      return;
    }

    // Penyegaran latar setelah mengirim pesan tidak boleh memunculkan skeleton;
    // daftarnya sudah benar di layar, hanya judul otomatisnya yang menyusul.
    if (!silent) setIsSessionsLoading(true);
    try {
      const data = await api.listSessions();
      const list = Array.isArray(data) ? data : [];
      setSessions(list);

      // Tandai di sidebar sesi mana saja yang sedang berjalan di background server (mis. setelah F5 refresh)
      const runningIds = list.filter((s) => s.is_running).map((s) => s.session_id || s.id).filter(Boolean);
      if (runningIds.length > 0) {
        setSessionLoadingMap((prev) => {
          const next = { ...prev };
          runningIds.forEach((rid) => { next[rid] = true; });
          return next;
        });
      }

      const activeSid = currentSessionIdRef.current;
      if (keepCurrentId && activeSid) {
        const exists = list.some((s) => (s.session_id || s.id) === activeSid);
        const isActiveInFlight = Boolean(isStreamActiveRef.current[activeSid] || recoveringSessionsRef.current[activeSid]);
        if (!exists && !isActiveInFlight) {
          setCurrentSessionId(null);
          setMessagesMap((prev) => ({
            ...prev,
            [DRAFT_SESSION_KEY]: [],
          }));
        }
      } else if (!keepCurrentId) {
        // Saat refresh (F5): pulihkan sesi terakhir yang sedang dibuka dari URL/sessionStorage
        // agar proses background tetap terlihat berjalan dan tidak hilang!
        let restoredSid = activeSid;
        try {
          restoredSid = restoredSid
            || new URLSearchParams(window.location.search).get('c')
            || sessionStorage.getItem('sap_assistant_active_session');
        } catch {}

        const validRestored = restoredSid && list.some((s) => (s.session_id || s.id) === restoredSid);
        if (validRestored) {
          loadSession(restoredSid, { forceRefresh: true });
        } else {
          setCurrentSessionId(null);
          setMessagesMap({
            [DRAFT_SESSION_KEY]: [],
          });
        }
      }
    } catch (err) {
      if (!(err instanceof ApiError && err.status === 401)) {
        setError({ message: err.message, retry: () => fetchSessions(keepCurrentId) });
      }
    } finally {
      if (!silent) setIsSessionsLoading(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isGuest, currentSessionId]);

  const recoverBackgroundMessage = useCallback(async (sessionId, maxAttempts = 120) => {
    if (!sessionId || isGuest) return false;
    if (recoveringSessionsRef.current[sessionId]) return false;
    recoveringSessionsRef.current[sessionId] = true;

    setSessionLoadingMap((prev) => ({ ...prev, [sessionId]: true }));
    setSessionProgressMap((prev) => ({
      ...prev,
      [sessionId]: prev[sessionId] || {
        stage: 'reconnecting',
        label: language === 'en' ? 'Resuming response…' : 'Melanjutkan jawaban…',
        step: 0,
        max_steps: 1,
      },
    }));

    try {
      for (let attempt = 0; attempt < maxAttempts; attempt++) {
        // Jika stream SSE langsung ternyata masih hidup dan aktif menerima data, serahkan ke SSE
        if (
          isStreamActiveRef.current[sessionId] &&
          Date.now() - (lastStreamActivityRef.current[sessionId] || 0) < 18000
        ) {
          return true;
        }

        let jobStatus = null;
        try {
          jobStatus = await api.sessionStatus(sessionId);
          if (jobStatus?.running) {
            setSessionLoadingMap((prev) => ({ ...prev, [sessionId]: true }));
            if (jobStatus.progress) {
              setSessionProgressMap((prev) => ({ ...prev, [sessionId]: jobStatus.progress }));
            }
            if (Array.isArray(jobStatus.steps) && jobStatus.steps.length > 0) {
              sessionStepsRef.current[sessionId] = jobStatus.steps;
              setSessionStepsMap((prev) => ({ ...prev, [sessionId]: jobStatus.steps }));
            } else if (jobStatus.progress) {
              recordProgressCheckpoint(sessionId, jobStatus.progress);
            }
          }
        } catch {
          jobStatus = null;
        }

        // Jika server sudah selesai (atau status tidak tersedia), cek apakah jawaban AI sudah masuk DB
        if (!jobStatus || !jobStatus.running) {
          try {
            const data = await api.sessionMessages(sessionId);
            if (Array.isArray(data) && data.length > 0) {
              const lastMsg = data[data.length - 1];
              if (lastMsg.role === 'ai' || lastMsg.role === 'assistant') {
                const finalizedSteps = recordProgressCheckpoint(sessionId, { stage: 'done' })
                  .filter((s) => s && s.stage !== 'done');
                const formatted = data.map((m, idx) => ({
                  id: m.id,
                  role: m.role === 'user' ? 'user' : 'assistant',
                  content: m.content,
                  sources: parseJsonList(m.sources),
                  artifacts: parseJsonList(m.artifacts),
                  attachments: parseJsonList(m.attachments),
                  usage: parseJsonObject(m.usage),
                  feedback: m.feedback || null,
                  created_at: m.created_at,
                  ...(idx === data.length - 1 && finalizedSteps.length > 0 ? { processSteps: finalizedSteps } : {}),
                }));
                setMessagesMap((prev) => ({ ...prev, [sessionId]: formatted }));
                setSessionErrorMap((prev) => ({ ...prev, [sessionId]: null }));
                resetStream(sessionId);
                fetchSessions(true, true);
                keepaliveManager.notifyWhenHidden({
                  title: 'Enterprise AI Assistant',
                  body: language === 'en' ? 'AI response is ready.' : 'Jawaban AI telah selesai.',
                });
                return true;
              }
            }
          } catch (e) {
            console.warn('Gagal memulihkan pesan background:', e);
          }

          // Server melaporkan tidak sedang berjalan dan sudah dicek 2x tanpa jawaban baru -> hentikan polling
          if (jobStatus && jobStatus.running === false && attempt >= 1) {
            return false;
          }
        }

        await new Promise((resolve) => setTimeout(resolve, 2000));
      }
      return false;
    } finally {
      delete recoveringSessionsRef.current[sessionId];
      // Jangan matikan indikator loading bila stream SSE aktif masih berjalan
      if (!isStreamActiveRef.current[sessionId]) {
        setSessionLoadingMap((prev) => ({ ...prev, [sessionId]: false }));
        setSessionProgressMap((prev) => ({ ...prev, [sessionId]: null }));
      }
    }
  }, [isGuest, language, fetchSessions, resetStream, recordProgressCheckpoint]);

  useEffect(() => {
    recoverBackgroundRef.current = recoverBackgroundMessage;
  }, [recoverBackgroundMessage]);

  const loadSuggestions = useCallback(async (force = false) => {
    setIsSuggestionsLoading(true);
    try {
      const res = await api.getSuggestions(language, force);
      if (res?.suggestions && Array.isArray(res.suggestions) && res.suggestions.length >= 3) {
        setDynamicSuggestions(res.suggestions);
        setIsDynamicSuggestions(res.dynamic !== false);
      } else {
        setDynamicSuggestions(null);
        setIsDynamicSuggestions(false);
      }
    } catch (err) {
      console.warn('Gagal memuat saran dinamis LLM, fallback ke default:', err);
      setDynamicSuggestions(null);
      setIsDynamicSuggestions(false);
    } finally {
      setIsSuggestionsLoading(false);
    }
  }, [language]);

  useEffect(() => {
    loadSuggestions();
  }, [user.username, user.role, user.division_code, language, loadSuggestions]);

  useEffect(() => {
    setSessions([]);
    setMessagesMap({ [DRAFT_SESSION_KEY]: [] });
    setSessionLoadingMap({});
    setSessionProgressMap({});
    setSessionErrorMap({});
    fetchSessions();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user.username, user.role]);

  // Sinkronisasi multi-tab: jika akun berubah di tab browser lain, update tab ini
  useEffect(() => {
    const handleStorageChange = (e) => {
      if (e.key === 'sap_assistant_user') {
        const currentUser = getStoredUser() || GUEST_USER;
        resetToHome();
        setUser(currentUser);
      }
    };
    window.addEventListener('storage', handleStorageChange);

    // ZERO-RELOAD AUTO-LOGIN LISTENER
    // Terima instruksi login langsung dari Dashboard PWA tanpa reload
    const handleDashboardMessage = (e) => {
      if (!e.data) return;
      if (e.data.type === 'AUTO_LOGIN_EXECUTE' && e.data.creds) {
        const { username, password } = e.data.creds;
        const currentUser = getStoredUser();
        // Hanya login jika belum ada sesi aktif
        if ((!currentUser || currentUser.role === 'guest') && username && password) {
          api.login(username, password)
            .then(data => {
              if (data && data.access_token) {
                // Simpan token & user
                const userData = {
                  username: data.username,
                  full_name: data.full_name || '',
                  role: data.role,
                  roles: data.roles || [data.role],
                  assistant_persona: data.assistant_persona,
                };
                saveSession(data.access_token, userData);

                // Update React State tanpa reload!
                resetToHome(false);
                setUser(userData);
                api.quotaSaya().then(setKuota).catch(() => setKuota(null));
                setIsLoginModalOpen(false);
                setCustomLoginMsg('');
                setError(null);
              }
            })
            .catch(err => console.error('Dashboard Auto-Login React Error:', err));
        }
      }
    };
    window.addEventListener('message', handleDashboardMessage);

    return () => {
      window.removeEventListener('storage', handleStorageChange);
      window.removeEventListener('message', handleDashboardMessage);
    };
  }, [resetToHome]);

  // Sinkronkan kembali percakapan saat kembali dari tab lain atau background/minimize di HP
  useEffect(() => {
    const handleVisibilityChange = () => {
      if (document.visibilityState !== 'visible' || isGuest || !currentSessionId) return;

      // Jika stream SSE masih hidup dan menerima heartbeat/event dalam 25 detik terakhir, biarkan lanjut alami
      const isAlive = isStreamActiveRef.current[currentSessionId];
      const lastActivity = lastStreamActivityRef.current[currentSessionId] || 0;
      if (isAlive && Date.now() - lastActivity < 25000) {
        return;
      }

      // Cek ke backend apakah proses masih jalan di background atau sudah selesai saat tab ditutup/dipindah
      api.sessionStatus(currentSessionId)
        .then((st) => {
          if (st?.running || sessionLoadingMap[currentSessionId]) {
            recoverBackgroundMessage(currentSessionId);
          } else {
            const cachedMsgs = messagesMap[currentSessionId] || [];
            const lastCached = cachedMsgs[cachedMsgs.length - 1];
            if (lastCached && lastCached.role === 'user') {
              recoverBackgroundMessage(currentSessionId, 3);
            }
          }
        })
        .catch(() => {
          if (sessionLoadingMap[currentSessionId]) {
            recoverBackgroundMessage(currentSessionId);
          }
        });
    };
    document.addEventListener('visibilitychange', handleVisibilityChange);
    return () => document.removeEventListener('visibilitychange', handleVisibilityChange);
  }, [isGuest, currentSessionId, sessionLoadingMap, messagesMap, recoverBackgroundMessage]);

  const createNewSession = () => {
    setError(null);
    setIsSidebarOpen(false);
    setCurrentSessionId(null);
    setActiveTab('chat');
    setMessagesMap((prev) => ({
      ...prev,
      [DRAFT_SESSION_KEY]: [],
    }));
    setSessionLoadingMap((prev) => ({
      ...prev,
      [DRAFT_SESSION_KEY]: false,
    }));
    setSessionProgressMap((prev) => ({
      ...prev,
      [DRAFT_SESSION_KEY]: null,
    }));
    setSessionErrorMap((prev) => ({
      ...prev,
      [DRAFT_SESSION_KEY]: null,
    }));
    loadSuggestions(true);
  };

  // Pintasan Keyboard Ctrl+K / Cmd+K untuk Percakapan Baru
  useEffect(() => {
    const handleKeyDown = (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        createNewSession();
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, []);

  const promptDeleteSession = (e, session) => {
    e.stopPropagation();
    const sid = session.session_id || session.id;
    setDeleteConfirmState({
      isOpen: true,
      sessionId: sid,
      title: session.title || (language === 'en' ? 'AI Conversation' : 'Percakapan AI'),
      isLoading: false,
    });
  };

  const handleConfirmDeleteSession = async () => {
    const sessionId = deleteConfirmState.sessionId;
    if (!sessionId) return;

    setDeleteConfirmState((prev) => ({ ...prev, isLoading: true }));
    try {
      await api.deleteSession(sessionId);
    } catch (err) {
      setError({ message: err.message });
      setDeleteConfirmState({ isOpen: false, sessionId: null, title: '', isLoading: false });
      return;
    }

    const remaining = sessions.filter((s) => (s.session_id || s.id) !== sessionId);
    setSessions(remaining);

    // Bersihkan state & abort jika ada proses aktif di session yang dihapus
    if (abortControllersRef.current[sessionId]) {
      abortControllersRef.current[sessionId].abort();
      delete abortControllersRef.current[sessionId];
    }
    setMessagesMap((prev) => {
      const copy = { ...prev };
      delete copy[sessionId];
      return copy;
    });
    setSessionLoadingMap((prev) => {
      const copy = { ...prev };
      delete copy[sessionId];
      return copy;
    });
    setSessionProgressMap((prev) => {
      const copy = { ...prev };
      delete copy[sessionId];
      return copy;
    });
    setSessionErrorMap((prev) => {
      const copy = { ...prev };
      delete copy[sessionId];
      return copy;
    });

    if (currentSessionId === sessionId) {
      if (remaining.length > 0) {
        loadSession(remaining[0].session_id || remaining[0].id);
      } else {
        setCurrentSessionId(null);
        setMessagesMap((prev) => ({
          ...prev,
          [DRAFT_SESSION_KEY]: [],
        }));
      }
    }

    setDeleteConfirmState({ isOpen: false, sessionId: null, title: '', isLoading: false });
  };

  const startRenameSession = (e, session) => {
    e.stopPropagation();
    setEditingSessionId(session.session_id || session.id);
    setEditingTitle(session.title || (language === 'en' ? 'AI Conversation' : 'Percakapan AI'));
  };

  const cancelRenameSession = (e) => {
    if (e) e.stopPropagation();
    setEditingSessionId(null);
    setEditingTitle('');
  };

  const saveRenameSession = async (e, sessionId) => {
    if (e) e.stopPropagation();
    const cleanTitle = editingTitle.trim();
    if (!cleanTitle) {
      cancelRenameSession();
      return;
    }
    try {
      await api.renameSession(sessionId, cleanTitle);
      setSessions((prev) =>
        prev.map((s) =>
          (s.session_id === sessionId || s.id === sessionId) ? { ...s, title: cleanTitle } : s
        )
      );
    } catch (err) {
      setError({ message: err.message });
    } finally {
      setEditingSessionId(null);
      setEditingTitle('');
    }
  };

  const stopGeneration = (targetSessionKey = activeSessionKey) => {
    delete isStreamActiveRef.current[targetSessionKey];
    delete lastStreamActivityRef.current[targetSessionKey];
    const controller = abortControllersRef.current[targetSessionKey];
    if (controller) {
      controller.abort();
      delete abortControllersRef.current[targetSessionKey];
    }
    abortStream(targetSessionKey);
    setSessionLoadingMap((prev) => ({ ...prev, [targetSessionKey]: false }));
    setSessionProgressMap((prev) => ({ ...prev, [targetSessionKey]: null }));
    recordProgressCheckpoint(targetSessionKey, null);
  };

  /**
   * `baseMessages` memaksa titik awal percakapan, dipakai oleh "buat ulang" dan
   * "edit pertanyaan". Tanpa itu fungsi ini membaca `messagesMap` dari closure
   * render saat ini — yang masih memuat pesan yang baru saja dipotong, sehingga
   * jawaban lama muncul kembali alih-alih tergantikan.
   */
  const handleSendMessage = async (text, attachments = [], baseMessages = null) => {
    // Wajib login: cegah pengiriman prompt jika berstatus tamu
    if (isGuest) {
      setCustomLoginMsg(t('login.requiredPrompt'));
      setIsLoginModalOpen(true);
      return;
    }

    setActiveTab('chat');

    let targetSessionId = currentSessionId;
    // Jika user terdaftar dan belum ada session aktif, buat session lebih dulu agar id-nya diketahui
    if (!isGuest && !targetSessionId) {
      try {
        // SAAT PERTAMA CHAT: Langsung gunakan potongan teks pertanyaan awal user
        const cleanInitialTitle = (text || '').trim().replace(/\s+/g, ' ').slice(0, 60) || (language === 'en' ? 'New Conversation' : 'Percakapan Baru');
        const newSess = await api.createSession(cleanInitialTitle);
        if (newSess?.session_id) {
          targetSessionId = newSess.session_id;
          currentSessionIdRef.current = targetSessionId;
          setCurrentSessionId(targetSessionId);
          const nowIso = new Date().toISOString();
          setSessions((prev) => {
            const filtered = prev.filter((s) => (s.session_id || s.id) !== targetSessionId);
            return [
              {
                session_id: targetSessionId,
                title: cleanInitialTitle,
                created_at: nowIso,
                updated_at: nowIso,
                is_running: true,
              },
              ...filtered,
            ];
          });
        }
      } catch (err) {
        console.warn('Pre-create session failed, backend will auto-create session:', err);
      }
    }

    const targetKey = targetSessionId || DRAFT_SESSION_KEY;

    const prevMessages = baseMessages ?? (messagesMap[targetKey] || []);
    const outgoing = [...prevMessages, {
      role: 'user',
      content: text,
      attachments,
      created_at: new Date().toISOString(),
    }];

    setMessagesMap((prev) => ({
      ...prev,
      [targetKey]: outgoing,
    }));
    setSessionLoadingMap((prev) => ({ ...prev, [targetKey]: true }));
    const initialProgress = { stage: 'connecting', label: t('thinking.connecting'), step: 0, max_steps: 6 };
    setSessionProgressMap((prev) => ({
      ...prev,
      [targetKey]: initialProgress,
    }));
    recordProgressCheckpoint(targetKey, { stage: '__init__', hasAttachments: Array.isArray(attachments) && attachments.length > 0 });
    setSessionErrorMap((prev) => ({ ...prev, [targetKey]: null }));
    resetStream(targetKey);

    const controller = new AbortController();
    abortControllersRef.current[targetKey] = controller;
    isStreamActiveRef.current[targetKey] = true;
    lastStreamActivityRef.current[targetKey] = Date.now();

    // Aktifkan Keep-Alive (WakeLock layar + Silent Web Audio di mobile) & siapkan izin notifikasi
    keepaliveManager.requestNotificationPermission().catch(() => {});
    keepaliveManager.startKeepalive().catch(() => {});

    let finalSessionId = null;
    let activeKey = targetKey;
    let liveSessionId = targetSessionId;
    const requestedSapTarget = connectorConfig.sapTarget || (activeServer.startsWith('sap:') ? activeServer.slice(4) : '');
    try {
      const history = prevMessages
        .filter((m) => !m.isWelcome)
        .map((m) => ({ role: m.role === 'user' ? 'user' : 'assistant', content: m.content }));

      const [activeSystemForPayload, activeTargetForPayload] = activeServer.split(':', 2);
      const initialConnectors = Array.isArray(connectorConfig.enabled)
        ? connectorConfig.enabled
        : ['sap', 'rag'];
      let sapTarget = connectorConfig.sapTarget || (activeSystemForPayload === 'sap' ? activeTargetForPayload : undefined);
      let sqlTarget = connectorConfig.sqlTarget || (activeSystemForPayload === 'sql' ? activeTargetForPayload : undefined);

      const sapAccess = sapTarget ? lookupMcpAccessTarget({ name: sapTarget, resource_key: `sap:${sapTarget}` }) : null;
      const sqlAccess = sqlTarget ? lookupMcpAccessTarget({ name: sqlTarget, resource_key: `sql:${sqlTarget}` }) : null;
      const isSapLocked = Boolean(sapTarget) && (!sapAccess || sapAccess.accessState !== 'approved');
      const isSqlLocked = Boolean(sqlTarget) && (!sqlAccess || sqlAccess.accessState !== 'approved');

      let safeActiveServer = activeServer;
      if (isSapLocked) {
        sapTarget = undefined;
        if (activeSystemForPayload === 'sap') safeActiveServer = 'general';
      }
      if (isSqlLocked) {
        sqlTarget = undefined;
        if (activeSystemForPayload === 'sql') safeActiveServer = 'general';
      }

      const isConnectorLocked = (connectorId) => !connectorAccess(connectorId).approvedTarget;
      const requestedConnectors = new Set(initialConnectors);
      const enabledConnectors = [...requestedConnectors].filter((c) => {
        if (c === 'sap' && isSapLocked) return false;
        if (c === 'sql' && isSqlLocked) return false;
        return !isConnectorLocked(c);
      });
      if (!enabledConnectors.includes('sap')) sapTarget = undefined;
      if (!enabledConnectors.includes('sql')) sqlTarget = undefined;
      if ((activeSystemForPayload === 'sap' && !enabledConnectors.includes('sap'))
        || (activeSystemForPayload === 'sql' && !enabledConnectors.includes('sql'))) {
        safeActiveServer = 'general';
      }
      const lockedConnectors = ['rag'].filter((connectorId) =>
        mcpAccessTargets.some((entry) => {
          const serverType = String(entry.serverType || '').toLowerCase();
          const resourceKey = String(entry.resourceKey || entry.resource_key || '').toLowerCase();
          return (serverType === connectorId || resourceKey.startsWith(`${connectorId}:`))
            && entry.accessState !== 'approved';
        }) && isConnectorLocked(connectorId),
      );
      const data = await chatWithProgress(
        {
          message: text,
          history,
          session_id: targetSessionId,
          active_server: safeActiveServer,
          enabled_connectors: enabledConnectors,
          locked_connectors: lockedConnectors,
          sap_target: sapTarget,
          sql_target: sqlTarget,
          attachment_ids: attachments.map((a) => a.upload_id),
          mode: selectedMode || undefined,
          language: language || 'id',
        },
        {
          signal: controller.signal,
          onHeartbeat: () => {
            lastStreamActivityRef.current[activeKey] = Date.now();
          },
          onSession: (info) => {
            const newSid = info?.session_id;
            if (!newSid) return;
            liveSessionId = newSid;
            finalSessionId = newSid;
            if (newSid !== activeKey) {
              const oldKey = activeKey;
              activeKey = newSid;
              // Migrasikan seluruh state aktif dari draft ke session_id asli agar pindah tab/refresh langsung kenal sesi ini
              isStreamActiveRef.current[newSid] = true;
              lastStreamActivityRef.current[newSid] = Date.now();
              abortControllersRef.current[newSid] = controller;
              if (sessionStepsRef.current[oldKey]) {
                sessionStepsRef.current[newSid] = sessionStepsRef.current[oldKey];
              }
              setMessagesMap((prev) => {
                const moved = prev[oldKey] || outgoing;
                const next = { ...prev, [newSid]: moved };
                if (oldKey === DRAFT_SESSION_KEY) delete next[DRAFT_SESSION_KEY];
                return next;
              });
              setSessionLoadingMap((prev) => ({
                ...prev,
                [newSid]: true,
                ...(oldKey === DRAFT_SESSION_KEY ? { [DRAFT_SESSION_KEY]: false } : {}),
              }));
              setSessionProgressMap((prev) => ({
                ...prev,
                [newSid]: prev[oldKey] || prev[newSid],
                ...(oldKey === DRAFT_SESSION_KEY ? { [DRAFT_SESSION_KEY]: null } : {}),
              }));
              setSessionStepsMap((prev) => ({
                ...prev,
                [newSid]: prev[oldKey] || prev[newSid] || [],
                ...(oldKey === DRAFT_SESSION_KEY ? { [DRAFT_SESSION_KEY]: [] } : {}),
              }));
              // Hanya pindah ke sesi baru bila pengguna masih berada di layar Draft (tidak sedang membuka chat lain)
              if (!currentSessionIdRef.current || currentSessionIdRef.current === oldKey) {
                setCurrentSessionId(newSid);
              }
              if (!isGuest) fetchSessions(true, true);
            }
          },
          onProgress: (event) => {
            lastStreamActivityRef.current[activeKey] = Date.now();
            setSessionProgressMap((prev) => ({ ...prev, [activeKey]: event }));
            recordProgressCheckpoint(activeKey, event);
          },
          onToken: (chunk) => {
            // Tampilkan token segera. Nilai null adalah token_reset dari
            // backend ketika draft berubah menjadi panggilan tool.
            lastStreamActivityRef.current[activeKey] = Date.now();
            appendToken(activeKey, chunk);
          },
        },
      );

      setSessionProgressMap((prev) => ({
        ...prev,
        [activeKey]: { ...prev[activeKey], stage: 'done', label: isEn ? 'Completed' : 'Selesai' },
      }));
      const finalizedSteps = recordProgressCheckpoint(activeKey, { stage: 'done' })
        .filter((s) => s && s.stage !== 'done');
      if (controller.signal.aborted) return;
      // Sinkronkan potongan terakhir dengan hasil final tanpa menunggu animasi
      // progress mencapai 100 persen.
      await flushAndFinish(activeKey, data.reply);

      const assistantMsg = {
        id: data.message_id,
        role: 'assistant',
        content: data.reply,
        sources: data.sources || [],
        artifacts: data.artifacts || [],
        processSteps: finalizedSteps,
        feedback: null,
        usage: data.usage || null,
        created_at: new Date().toISOString(),
      };

      finalSessionId = data.session_id || targetSessionId;

      // Sesi yang baru saja dipakai harus pindah ke urutan teratas — termasuk
      // percakapan lama yang dilanjutkan hari ini. Diperbarui langsung di sini
      // supaya tidak perlu menunggu daftar sesi dimuat ulang dari server.
      if (finalSessionId) {
        const now = new Date().toISOString();
        setSessions((prev) =>
          prev
            .map((sess) =>
              (sess.session_id || sess.id) === finalSessionId
                ? { ...sess, updated_at: now }
                : sess,
            )
            .sort((a, b) =>
              new Date(b.updated_at || b.created_at || 0) -
              new Date(a.updated_at || a.created_at || 0),
            ),
        );
      }

      setMessagesMap((prev) => {
        // `outgoing` adalah kebenaran untuk pengiriman ini; isi map hanya dipakai
        // bila ada pesan lain yang menyusul selama permintaan berjalan.
        const cached = prev[targetKey] || [];
        const existingOutgoing = cached.length > outgoing.length ? cached : outgoing;
        // Sematkan id pesan pengguna dari server agar tombol "edit pertanyaan"
        // tahu dari mana riwayat harus dipotong.
        const withIds = existingOutgoing.map((m, i) =>
          i === existingOutgoing.length - 1 && m.role === 'user' && data.user_message_id
            ? { ...m, id: data.user_message_id }
            : m,
        );
        const updated = [...withIds, assistantMsg];
        if (finalSessionId && finalSessionId !== targetKey) {
          const nextMap = { ...prev, [finalSessionId]: updated };
          if (targetKey === DRAFT_SESSION_KEY) {
            delete nextMap[DRAFT_SESSION_KEY];
          }
          return nextMap;
        }
        return { ...prev, [targetKey]: updated };
      });

      if (data.session_id && !targetSessionId && (!currentSessionIdRef.current || currentSessionIdRef.current === data.session_id)) {
        setCurrentSessionId(data.session_id);
      }
      if (data.session_title && (data.session_id || targetSessionId)) {
        const sid = data.session_id || targetSessionId;
        setSessions((prev) => prev.map((s) => (s.session_id === sid ? { ...s, title: data.session_title } : s)));
      }
      if (data.quota) setKuota(data.quota);
      if (!isGuest) fetchSessions(true, true);

      // Notifikasi saat jawaban selesai jika tab sedang di-minimize/background
      keepaliveManager.notifyWhenHidden({
        title: 'Enterprise AI Assistant',
        body: language === 'en' ? 'AI response is ready.' : 'Jawaban AI telah selesai diproses.',
      });
    } catch (err) {
      if (err.name === 'AbortError') {
        setMessagesMap((prev) => ({
          ...prev,
          [targetKey]: [...(prev[targetKey] || outgoing), { role: 'assistant', content: language === 'en' ? '_Request cancelled._' : '_Permintaan dibatalkan._' }],
        }));
        return;
      }
      const credentialDetail = (() => {
        if (err?.detail && typeof err.detail === 'object') return err.detail;
        for (const value of [err?.detail, err?.message]) {
          if (typeof value !== 'string') continue;
          try {
            const parsed = JSON.parse(value);
            if (parsed && typeof parsed === 'object') return parsed;
          } catch { /* ordinary error text */ }
        }
        return null;
      })();
      const credentialCode = err?.code || credentialDetail?.code;
      if (credentialCode === 'NEED_SAP_CREDENTIAL' || credentialCode === 'SAP_CREDENTIAL_INVALID') {
        setMessagesMap((prev) => ({ ...prev, [targetKey]: prevMessages }));
        const target = String(credentialDetail?.target || requestedSapTarget || '').replace(/^sap:/i, '');
        setSapCredentialIssue({ code: credentialCode, target });
        openSettings('sap');
        return;
      }

      // Kuota tamu habis: arahkan ke login, bukan tampilkan error mentah.
      // Pengguna yang sudah masuk tidak dibantu modal login — kuotanya yang
      // habis, bukan sesinya. Angka pada banner disegarkan supaya cocok.
      if (err instanceof ApiError && err.status === 429) {
        setMessagesMap((prev) => ({ ...prev, [targetKey]: prevMessages }));
        if (isGuest) {
          setCustomLoginMsg(t('login.guestLimitReached'));
          setIsLoginModalOpen(true);
        } else {
          api.quotaSaya().then(setKuota).catch(() => {});
          setSessionErrorMap((prev) => ({ ...prev, [targetKey]: { message: err.message } }));
        }
        return;
      }

      // Bila koneksi terputus / terhenti saat pindah tab atau HP di-minimize,
      // pulihkan proses background dari server (baik sesi lama maupun chat baru yang sudah dapat session_id)
      const recoverId = liveSessionId || finalSessionId || targetSessionId;
      if (!isGuest && recoverId && (err?.status === 0 || !err?.status || err?.status >= 500)) {
        const recovered = await recoverBackgroundMessage(recoverId);
        if (recovered) return;
      }

      setMessagesMap((prev) => ({ ...prev, [targetKey]: outgoing }));
      setSessionErrorMap((prev) => ({
        ...prev,
        [targetKey]: { message: err.message, retry: () => { setMessagesMap((p) => ({ ...p, [targetKey]: prevMessages })); handleSendMessage(text, attachments, prevMessages); } },
      }));
    } finally {
      keepaliveManager.stopKeepalive().catch(() => {});
      delete isStreamActiveRef.current[targetKey];
      delete lastStreamActivityRef.current[targetKey];
      delete abortControllersRef.current[targetKey];
      if (finalSessionId) {
        delete isStreamActiveRef.current[finalSessionId];
        delete lastStreamActivityRef.current[finalSessionId];
        delete abortControllersRef.current[finalSessionId];
      }
      setSessionLoadingMap((prev) => ({
        ...prev,
        [targetKey]: false,
        ...(finalSessionId ? { [finalSessionId]: false } : {}),
        [DRAFT_SESSION_KEY]: false,
      }));
      setSessionProgressMap((prev) => ({
        ...prev,
        [targetKey]: null,
        ...(finalSessionId ? { [finalSessionId]: null } : {}),
        [DRAFT_SESSION_KEY]: null,
      }));
      delete sessionStepsRef.current[targetKey];
      if (finalSessionId) delete sessionStepsRef.current[finalSessionId];
      delete sessionStepsRef.current[DRAFT_SESSION_KEY];
      setSessionStepsMap((prev) => ({
        ...prev,
        [targetKey]: [],
        ...(finalSessionId ? { [finalSessionId]: [] } : {}),
        [DRAFT_SESSION_KEY]: [],
      }));
      resetStream(targetKey);
      if (finalSessionId && finalSessionId !== targetKey) {
        resetStream(finalSessionId);
      }
    }
  };

  /**
   * Buat ulang jawaban terakhir.
   *
   * Jawaban lama dihapus di server lebih dulu; bila tidak, riwayat yang dikirim
   * ke model akan memuat dua versi jawaban untuk satu pertanyaan yang sama.
   */
  const handleRegenerate = async () => {
    const messages = messagesMap[activeSessionKey] || [];
    const lastAssistantIndex = messages.map((m) => m.role).lastIndexOf('assistant');
    if (lastAssistantIndex < 1) return;

    const lastUser = messages[lastAssistantIndex - 1];
    if (!lastUser || lastUser.role !== 'user') return;

    // Dipotong mulai dari PERTANYAANNYA, bukan dari jawabannya: pertanyaan itu
    // dikirim ulang di bawah dan akan tersimpan lagi, sehingga bila yang lama
    // dibiarkan, satu pertanyaan tercatat dua kali di riwayat.
    const cutFrom = lastUser.id || messages[lastAssistantIndex].id;
    if (cutFrom && !isGuest) {
      try {
        await api.truncateFromMessage(cutFrom);
      } catch (err) {
        setSessionErrorMap((prev) => ({
          ...prev,
          [activeSessionKey]: { message: language === 'en' ? `Failed to prepare regenerate: ${err.message}` : `Gagal menyiapkan pembuatan ulang: ${err.message}` },
        }));
        return;
      }
    }

    // Pertanyaannya sendiri tetap tersimpan; yang dikirim ulang hanya jawabannya.
    const base = messages.slice(0, lastAssistantIndex - 1);
    setMessagesMap((prev) => ({ ...prev, [activeSessionKey]: base }));
    await handleSendMessage(lastUser.content, lastUser.attachments || [], base);
  };

  /**
   * Ubah sebuah pertanyaan lalu kirim ulang. Seluruh percakapan sesudah titik
   * itu ikut dibuang karena sudah tidak lagi menjawab pertanyaan yang sama.
   */
  const handleEditMessage = async (message, newText) => {
    const cleaned = (newText || '').trim();
    if (!cleaned || cleaned === message.content) return;

    const messages = messagesMap[activeSessionKey] || [];
    const index = messages.indexOf(message);
    if (index < 0) return;

    if (message.id && !isGuest) {
      try {
        await api.truncateFromMessage(message.id);
      } catch (err) {
        setSessionErrorMap((prev) => ({
          ...prev,
          [activeSessionKey]: { message: language === 'en' ? `Failed to save changes: ${err.message}` : `Gagal menyimpan perubahan: ${err.message}` },
        }));
        return;
      }
    }

    const base = messages.slice(0, index);
    setMessagesMap((prev) => ({ ...prev, [activeSessionKey]: base }));
    await handleSendMessage(cleaned, message.attachments || [], base);
  };


  const handleLogout = () => {
    api.logout().catch(() => {});
    clearSession();
    setUser(GUEST_USER);
    setActiveTab('dashboard');
    setIsSidebarOpen(false);
    setIsUserMenuOpen(false);
    setSessions([]);
    setCurrentSessionId(null);
    setMessagesMap({ [DRAFT_SESSION_KEY]: [] });
    setSessionLoadingMap({});
    setSessionProgressMap({});
    setSessionErrorMap({});
    fetchServers();
    fetchModes();
    // Langsung munculkan form login saat user logout
    setIsLoginModalOpen(true);
  };

  // Target sistem (sap / sql) dan target server aktif
  const activeSystem = activeServer.startsWith('sql:') ? 'sql' : activeServer.startsWith('sap:') ? 'sap' : '';
  const activeInstanceAlias = activeServer.includes(':') ? activeServer.split(':')[1] : activeServer;

  const selectedServer = !activeServer ? null : activeSystem === 'sql'
    ? sqlSubServers.find((s) => aliasOf(s) === activeInstanceAlias || s.name === activeInstanceAlias)
    : sapSubServers.find((s) => aliasOf(s) === activeInstanceAlias);

  const isProductionTarget = Boolean(
    selectedServer?.production_warning ||
    selectedServer?.environment === 'production' ||
    selectedServer?.name?.toLowerCase()?.includes('prod') ||
    selectedServer?.name?.toLowerCase()?.includes('prd') ||
    selectedServer?.sid?.toLowerCase()?.includes('prt') ||
    selectedServer?.sid?.toLowerCase()?.includes('trp')
  );

  const hasMultipleTargets = (sapSubServers.length + sqlSubServers.length) > 1;

  const ThemeIcon = THEME_ICON[theme];

  return (
    <div className="app-shell fixed inset-0 h-full w-full flex bg-surface text-content overflow-hidden font-sans overscroll-none">

      {/* Latar gelap untuk drawer sidebar di layar sempit */}
      {!isAdminOpen && isSidebarOpen && (
        <div
          className={`fixed inset-0 bg-black/50 z-30 ${compactLandscape ? '' : 'md:hidden'}`}
          onClick={() => setIsSidebarOpen(false)}
          aria-hidden="true"
        />
      )}

      {/* ================= SIDEBAR ================= */}
      <aside
        className={`fixed inset-y-0 left-0 w-72 max-w-[85vw] bg-surface-raised/95 dark:bg-surface-sunken/95 backdrop-blur-xl border-r border-line
          flex flex-col z-40 shrink-0 transition-transform duration-200 pt-safe overflow-y-auto
          ${compactLandscape ? '' : 'md:static'}
          ${isAdminOpen ? 'hidden md:hidden pointer-events-none' : ''}
          ${isSidebarOpen
            ? 'translate-x-0 shadow-2xl'
            : `-translate-x-full ${compactLandscape ? '' : 'md:translate-x-0'}`}`}
        aria-label={language === 'en' ? 'Conversation navigation' : 'Navigasi percakapan'}
      >
        <div className="p-3.5 sm:p-4 border-b border-line/70 flex items-center justify-between bg-surface-raised/50 backdrop-blur-md">
          <div className="flex items-center gap-3">
            {/* Logo matching mockup: Rounded-2xl vibrant blue/indigo square with overlapping cyan/sky AI badge */}
            <div className="relative w-10 h-10 rounded-2xl bg-gradient-to-br from-blue-600 via-indigo-600 to-indigo-700 shadow-md shadow-indigo-500/25 border border-white/20 shrink-0 overflow-hidden flex items-center justify-center">
              <span className="font-extrabold text-[17px] text-white tracking-tight -translate-x-1.5 -translate-y-0.5 select-none">
                E
              </span>
              <div className="absolute bottom-0 right-0 w-5 h-5 bg-gradient-to-br from-sky-400 to-blue-500 rounded-tl-xl flex items-center justify-center shadow-xs">
                <span className="text-[9px] font-black text-white leading-none tracking-tight">AI</span>
              </div>
            </div>
            <div>
              <div className="flex items-center gap-1.5">
                <span className="text-sm font-extrabold tracking-tight font-display text-content">
                  Enterprise AI
                </span>
                <span className="text-[10px] uppercase font-bold text-blue-600 dark:text-blue-400 px-2 py-0.5 bg-blue-50 dark:bg-blue-950/60 rounded-full tracking-wider border border-blue-200/60 dark:border-blue-800/60 shadow-2xs">
                  ASSISTANT
                </span>
              </div>
              <div className="flex items-center gap-1.5 mt-0.5">
                <span className="w-2 h-2 rounded-full bg-emerald-500 shadow-xs"></span>
                <span className="text-[11px] text-content-muted font-medium">Online</span>
              </div>
            </div>
          </div>
          <button
            onClick={() => setIsSidebarOpen(false)}
            className="md:hidden p-1.5 rounded-lg text-content-muted hover:bg-surface-hover hover:text-content cursor-pointer transition-colors"
            aria-label={t('nav.closeSidebar')}
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="p-3 pb-2 space-y-2">
          {/* New Chat Button matching mockup: Rounded-2xl vibrant sky blue button with pill (+) icon */}
          <button
            onClick={createNewSession}
            className="w-full flex items-center justify-center gap-2.5 py-2.5 sm:py-3 px-4 bg-gradient-to-r from-blue-600 via-blue-500 to-sky-500 hover:from-blue-500 hover:to-sky-400 dark:bg-none dark:bg-[#2a2f3b] dark:hover:bg-[#343a49] text-white dark:text-[#eceef2] rounded-2xl text-xs sm:text-sm font-bold shadow-md shadow-blue-500/25 hover:shadow-blue-500/40 dark:shadow-none border border-white/20 dark:border-white/15 transition-all active:scale-[0.98] cursor-pointer group"
          >
            <span className="w-5 h-5 rounded-full bg-white/25 group-hover:bg-white/35 flex items-center justify-center transition-colors shadow-2xs shrink-0">
              <Plus className="w-3 h-3 stroke-[2.5]" aria-hidden="true" />
            </span>
            <span className="tracking-wide">{t('sidebar.newChat')}</span>
          </button>

          {!isGuest && (
            <div className="relative">
              <Search
                className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-content-subtle"
                aria-hidden="true"
              />
              <input
                type="search"
                value={sessionQuery}
                onChange={(e) => setSessionQuery(e.target.value)}
                placeholder={t('sidebar.searchSessions')}
                aria-label={t('sidebar.searchSessions')}
                className="w-full rounded-xl border border-line bg-surface-sunken/80 py-1.5 sm:py-2 pr-8 text-xs text-content placeholder:text-content-subtle outline-none transition-all hover:border-line-strong focus:border-accent focus:bg-surface-sunken focus:ring-2 focus:ring-accent/20"
                style={{ paddingLeft: '2.125rem' }}
              />
              {sessionQuery && (
                <button
                  type="button"
                  onClick={() => setSessionQuery('')}
                  className="absolute right-2 top-1/2 -translate-y-1/2 rounded-md p-1 text-content-subtle hover:bg-surface-hover hover:text-content cursor-pointer transition-colors"
                  aria-label={t('common.clearSearch')}
                >
                  <X className="h-3 w-3" aria-hidden="true" />
                </button>
              )}
            </div>
          )}
        </div>

        <nav className="flex-1 overflow-y-auto px-2.5 sm:px-3 space-y-3 py-2 overscroll-contain" style={{ overscrollBehavior: 'contain', WebkitOverflowScrolling: 'touch' }} aria-label={t('sidebar.history')}>
          {searchResults !== null ? (
            <div className="space-y-1">
              <h2 className="px-2.5 py-0.5 text-[10px] font-bold uppercase tracking-wider text-content-subtle">
                {isSearching
                  ? t('common.loading')
                  : `${searchResults.length} results for "${sessionQuery.trim()}"`}
              </h2>
              {!isSearching && searchResults.length === 0 && (
                <p className="py-6 text-center text-xs text-content-subtle">
                  {t('sidebar.noSessions')}
                </p>
              )}
              {searchResults.map((hit) => (
                <button
                  key={hit.session_id}
                  onClick={() => {
                    setSessionQuery('');
                    loadSession(hit.session_id);
                    setIsSidebarOpen(false);
                  }}
                  className="w-full rounded-xl border border-transparent px-2.5 py-2 text-left transition-colors hover:border-line hover:bg-surface-hover cursor-pointer"
                >
                  <span className="block truncate text-xs font-semibold text-content">
                    {hit.title || (language === 'en' ? 'AI Chat' : 'Obrolan AI')}
                  </span>
                  {hit.snippet && (
                    <span className="mt-0.5 line-clamp-2 block text-[11px] leading-snug text-content-muted">
                      {hit.snippet}
                    </span>
                  )}
                </button>
              ))}
            </div>
          ) : isSessionsLoading ? (
            <div className="space-y-2 p-2" aria-busy="true" aria-label={t('common.loadingSessions')}>
              <div className="h-8 sm:h-9 bg-surface-sunken rounded-xl animate-pulse" />
              <div className="h-8 sm:h-9 bg-surface-sunken rounded-xl animate-pulse w-4/5" />
              <div className="h-8 sm:h-9 bg-surface-sunken rounded-xl animate-pulse w-3/4" />
            </div>
          ) : sessions.length === 0 ? (
            <p className="text-center py-6 sm:py-8 text-xs text-content-subtle">
              {isGuest ? t('sidebar.guestDesc') : t('sidebar.noSessions')}
            </p>
          ) : (
            groupSessionsByDate(sessions, t).map((group) => (
              <div key={group.label} className="space-y-1">
                <div className="flex items-center gap-2 px-2.5 py-1">
                  <span className="text-[10px] font-bold tracking-wider text-content-subtle uppercase">
                    {group.label}
                  </span>
                  <div className="h-px flex-1 bg-line/50" />
                </div>
                <div className="space-y-0.5">
                  {group.items.map((session) => {
                    const sid = session.session_id || session.id;
                    const isActive = sid === currentSessionId;
                    const isEditing = sid === editingSessionId;

                    if (isEditing) {
                      return (
                        <div
                          key={sid}
                          className="flex items-center gap-1 px-2.5 py-1.5 rounded-xl bg-surface-raised border border-accent/50 shadow-xs"
                          onClick={(e) => e.stopPropagation()}
                        >
                          <input
                            type="text"
                            value={editingTitle}
                            onChange={(e) => setEditingTitle(e.target.value)}
                            onKeyDown={(e) => {
                              if (e.key === 'Enter') saveRenameSession(e, sid);
                              if (e.key === 'Escape') cancelRenameSession(e);
                            }}
                            autoFocus
                            maxLength={100}
                            className="flex-1 min-w-0 bg-transparent text-xs text-content font-medium px-1.5 py-0.5 focus:outline-none"
                          />
                          <button
                            onClick={(e) => saveRenameSession(e, sid)}
                            className="p-1 text-accent hover:bg-surface-hover rounded-md transition-colors cursor-pointer"
                            title={t('sidebar.saveTitle')}
                            aria-label={t('sidebar.saveTitle')}
                          >
                            <Check className="w-3.5 h-3.5" aria-hidden="true" />
                          </button>
                          <button
                            onClick={(e) => cancelRenameSession(e)}
                            className="p-1 text-content-subtle hover:bg-surface-hover rounded-md transition-colors cursor-pointer"
                            title={t('sidebar.cancelRename')}
                            aria-label={t('sidebar.cancelRename')}
                          >
                            <X className="w-3.5 h-3.5" aria-hidden="true" />
                          </button>
                        </div>
                      );
                    }

                    const isThisSessionProcessing = Boolean(sessionLoadingMap[sid]);

                    return (
                      <div
                        key={sid}
                        className={`group relative flex items-center justify-between rounded-xl text-xs transition-all ${
                          isActive
                            ? 'bg-accent/15 text-accent font-semibold border border-accent/30 shadow-xs shadow-accent/5'
                            : 'text-content-muted hover:bg-surface-hover/80 hover:text-content'
                        }`}
                      >
                        <button
                          onClick={() => loadSession(sid)}
                          className="flex items-center gap-2.5 truncate flex-1 text-left px-2.5 sm:px-3 py-2 sm:py-2.5 cursor-pointer min-w-0"
                          aria-current={isActive ? 'page' : undefined}
                        >
                          {isThisSessionProcessing ? (
                            <Loader2 className="w-3.5 h-3.5 shrink-0 animate-spin text-accent" aria-label={t('common.processing')} />
                          ) : (
                            <MessageSquare className={`w-3.5 h-3.5 shrink-0 transition-colors ${isActive ? 'text-accent' : 'text-content-subtle group-hover:text-content-muted'}`} aria-hidden="true" />
                          )}
                          <span
                            className="session-title-marquee"
                            title={session.title || (language === 'en' ? 'AI Chat' : 'Obrolan AI')}
                          >
                            <span className="session-title-marquee__track">
                              <span>{session.title || (language === 'en' ? 'AI Chat' : 'Obrolan AI')}</span>
                              <span aria-hidden="true">{session.title || (language === 'en' ? 'AI Chat' : 'Obrolan AI')}</span>
                            </span>
                          </span>
                        </button>
                        <div className="flex items-center gap-0.5 pr-1.5 opacity-100 sm:opacity-0 sm:group-hover:opacity-100 focus-within:opacity-100 transition-opacity shrink-0">
                          <button
                            onClick={(e) => startRenameSession(e, session)}
                            className="p-1 text-content-subtle hover:text-accent rounded-md hover:bg-surface-raised transition-colors cursor-pointer"
                            title={t('sidebar.rename')}
                            aria-label={`${t('sidebar.rename')} ${session.title || ''}`}
                          >
                            <Pencil className="w-3 h-3 sm:w-3.5 sm:h-3.5" aria-hidden="true" />
                          </button>
                          <button
                            onClick={(e) => promptDeleteSession(e, session)}
                            className="p-1 text-content-subtle hover:text-danger rounded-md hover:bg-surface-raised transition-colors cursor-pointer"
                            title={t('sidebar.deleteSession')}
                            aria-label={`${t('sidebar.deleteSession')} ${session.title || ''}`}
                          >
                            <Trash2 className="w-3 h-3 sm:w-3.5 sm:h-3.5" aria-hidden="true" />
                          </button>
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>
            ))
          )}
        </nav>

        <div className="pwa-sidebar-footer p-3 border-t border-line/70 bg-surface-raised/95 backdrop-blur-md pb-[max(0.75rem,env(safe-area-inset-bottom))] shrink-0 space-y-2">
          <button
            type="button"
            onClick={() => {
              setActiveTab('dashboard');
              setIsSidebarOpen(false);
            }}
            aria-current={activeTab === 'dashboard' ? 'page' : undefined}
            className={`group w-full flex items-center gap-2.5 rounded-xl border px-3 py-2.5 text-left text-xs font-semibold transition-all cursor-pointer ${
              activeTab === 'dashboard'
                ? 'border-accent/30 bg-accent/10 text-accent shadow-xs'
                : 'border-line/70 bg-surface-raised text-content-muted hover:border-accent/30 hover:bg-accent/5 hover:text-accent'
            }`}
          >
            <span className={`flex h-7 w-7 shrink-0 items-center justify-center rounded-lg ${
              activeTab === 'dashboard' ? 'bg-accent/15' : 'bg-surface-sunken group-hover:bg-accent/10'
            }`}>
              <LayoutDashboard className="h-4 w-4" aria-hidden="true" />
            </span>
            <span className="min-w-0 flex-1 truncate">{t('sidebar.dashboard')}</span>
            {activeTab === 'dashboard' && <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent" />}
          </button>

          {user.role === 'superadmin' && (
            <button
              onClick={() => {
                setIsSidebarOpen(false);
                setIsAdminOpen(true);
              }}
              className="w-full flex items-center justify-between px-3 py-2 rounded-xl text-xs font-semibold bg-gradient-to-r from-amber-500/15 via-amber-500/10 to-amber-500/5 border border-amber-500/40 text-amber-800 dark:text-amber-300 hover:from-amber-500/25 hover:border-amber-500/60 hover:text-amber-950 dark:hover:text-amber-200 transition-all shadow-xs shadow-amber-500/10 cursor-pointer group"
            >
              <span className="flex items-center gap-2.5">
                <span className="p-1 rounded-lg bg-amber-500/20 text-amber-700 dark:text-amber-400 group-hover:scale-105 transition-transform">
                  <ShieldCheck className="w-3.5 h-3.5" aria-hidden="true" />
                </span>
                <span className="font-bold tracking-tight">{t('sidebar.adminPanel')}</span>
              </span>
              <span className="text-[9px] bg-gradient-to-r from-amber-500 to-amber-600 text-slate-950 font-black px-1.5 py-0.5 rounded-md shadow-2xs tracking-wider uppercase">SUPER</span>
            </button>
          )}

          {isGuest ? (
            /* Tampilan Tamu (Guest): Langsung tombol Tema + tombol Masuk Akun tanpa dropdown/menu gerigi */
            <div className="flex items-center justify-between p-2.5 rounded-xl bg-surface-sunken/60 hover:bg-surface-sunken/90 border border-line/70 transition-all">
              <div className="flex items-center gap-2.5 min-w-0 pr-1">
                <div className="relative shrink-0">
                  <div
                    className="w-8 h-8 rounded-xl bg-gradient-to-br from-slate-500 to-slate-700 text-white flex items-center justify-center font-bold text-xs shadow-xs select-none"
                    title={t('sidebar.guestWarning')}
                  >
                    GU
                  </div>
                  <span
                    className="absolute -bottom-0.5 -right-0.5 w-2.5 h-2.5 rounded-full bg-emerald-500 ring-2 ring-surface-sunken"
                    title={t('common.online')}
                  />
                </div>
                <div className="min-w-0">
                  <div className="text-xs font-semibold truncate text-content leading-tight">
                    Guest
                  </div>
                  <div className="mt-1 flex items-center">
                    <span className="inline-flex items-center px-1.5 py-0.5 rounded-md text-[9px] font-semibold border bg-slate-100 dark:bg-slate-800/60 text-content-muted border-line/60">
                      Guest
                    </span>
                  </div>
                </div>
              </div>

              <div className="flex items-center gap-1.5 shrink-0">
                {/* Tombol Langsung Dark / Light mode */}
                <button
                  type="button"
                  onClick={() => cycleTheme()}
                  className="w-8 h-8 rounded-xl border border-transparent hover:border-line/60 text-content-muted hover:text-content hover:bg-surface-hover/80 transition-all cursor-pointer flex items-center justify-center"
                  title={t('nav.theme')}
                  aria-label={t('nav.theme')}
                >
                  <ThemeIcon className="w-4 h-4" aria-hidden="true" />
                </button>

                {/* Tombol Langsung Masuk / Login */}
                <button
                  type="button"
                  onClick={() => {
                    setCustomLoginMsg('');
                    setIsLoginModalOpen(true);
                  }}
                  className="flex items-center gap-1.5 px-3 py-1.5 rounded-xl bg-accent hover:bg-accent-hover text-white text-xs font-semibold transition-colors cursor-pointer active:scale-95 shadow-xs"
                  title={t('sidebar.loginPrompt')}
                >
                  <LogIn className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                  <span>{t('sidebar.loginPrompt')}</span>
                </button>
              </div>
            </div>
          ) : (
            /* Tampilan User Terdaftar: Profil Card + Dropup Menu (...) sesuai Mockup */
            <div className="flex items-center justify-between p-3 rounded-2xl bg-surface-sunken/60 hover:bg-surface-sunken border border-line/80 shadow-xs transition-all">
              <div className="flex items-center gap-3 min-w-0 pr-1">
                <div className="relative shrink-0">
                  <div
                    className="w-9 h-9 rounded-2xl bg-gradient-to-br from-blue-600 via-blue-600 to-sky-500 text-white flex items-center justify-center font-bold text-xs shadow-sm ring-2 ring-white dark:ring-slate-850 select-none"
                    title={user.full_name || user.username}
                  >
                    {getUserInitials(user)}
                  </div>
                  <span
                    className="absolute -bottom-0.5 -right-0.5 w-3 h-3 rounded-full bg-emerald-500 ring-2 ring-surface-raised shadow-xs"
                    title={t('common.online')}
                  />
                </div>
                <div className="min-w-0">
                  <div
                    className="text-xs font-bold truncate text-content tracking-tight leading-tight"
                    title={user.full_name ? `${user.full_name} (${user.username})` : user.username}
                  >
                    {user.full_name || user.username}
                  </div>
                  <div className="mt-1 flex items-center gap-1.5 flex-wrap">
                    {(() => {
                      const displayRole = (user.roles && user.roles.length > 0) ? user.roles[0] : (user.role || 'user');
                      if (displayRole === 'user') return null;
                      return (
                        <span className="inline-flex items-center px-2 py-0.5 rounded-lg text-[10px] font-semibold bg-slate-100 dark:bg-slate-800 text-slate-700 dark:text-slate-300 border border-slate-300/80 dark:border-slate-700 shadow-2xs">
                          {getUserRoleLabel(displayRole, isEn)}
                        </span>
                      );
                    })()}
                    {(user.department_code || user.department_name) && (
                      <span
                        className="inline-flex items-center gap-1 px-2 py-0.5 rounded-lg text-[10px] font-semibold bg-sky-50 dark:bg-sky-950/60 text-sky-600 dark:text-sky-400 border border-sky-200/80 dark:border-sky-800/80 shadow-2xs"
                        title={user.department_name || user.department_code}
                      >
                        <Building2 className="w-2.5 h-2.5 shrink-0 opacity-80" />
                        <span className="truncate max-w-[8rem] sm:max-w-[10rem]">{user.department_name || user.department_code}</span>
                      </span>
                    )}
                  </div>
                </div>
              </div>

              {/* 1 Tombol Ringkas & Cantik Dropup Trigger */}
              <div className="relative shrink-0" ref={userMenuRef}>
                <button
                  type="button"
                  onClick={() => setIsUserMenuOpen((prev) => !prev)}
                  className={`w-8 h-8 rounded-xl border transition-all cursor-pointer flex items-center justify-center ${
                    isUserMenuOpen
                      ? 'bg-accent/15 border-accent/30 text-accent shadow-xs'
                      : 'border-transparent text-content-subtle hover:text-content hover:bg-surface-hover/80 hover:border-line/60'
                  }`}
                  aria-label={t('common.userOptions')}
                  aria-haspopup="true"
                  aria-expanded={isUserMenuOpen}
                  title={t('common.accountOptions')}
                >
                  <MoreVertical className="w-4 h-4" aria-hidden="true" />
                </button>

                {/* Dropdown Ke Atas (Dropup Menu) */}
                {isUserMenuOpen && (
                  <div
                    className="absolute bottom-full right-0 mb-2.5 w-64 rounded-2xl bg-surface-raised border border-line shadow-2xl py-1.5 z-50 animate-in fade-in slide-in-from-bottom-2 duration-150 backdrop-blur-xl"
                    role="menu"
                  >
                    {/* Header Profil Singkat */}
                    <div className="px-3.5 py-3 border-b border-line/60 mb-1 bg-surface-sunken/40 rounded-t-2xl">
                      <div className="flex items-center gap-2.5">
                        <div className="w-8 h-8 rounded-xl bg-gradient-to-tr from-accent to-accent-hover text-white font-bold text-xs flex items-center justify-center shadow-xs shrink-0 select-none">
                          {getUserInitials(user)}
                        </div>
                        <div className="min-w-0 flex-1">
                          <div className="text-xs font-bold text-content truncate leading-tight tracking-tight">
                            {user.full_name || user.username}
                          </div>
                          <div className="flex items-center gap-1.5 mt-1 flex-wrap">
                            {(user.username && user.full_name && user.username !== user.full_name) && (
                              <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-semibold text-content-secondary bg-surface border border-line/70 tracking-wide font-sans leading-none">
                                {user.username}
                              </span>
                            )}
                            {(() => {
                              const displayRole = (user.roles && user.roles.length > 0) ? user.roles[0] : (user.role || 'user');
                              if (displayRole === 'user') return null;
                              return (
                                <span className={`inline-flex items-center px-1.5 py-0.5 rounded text-[9px] font-bold uppercase tracking-wider border leading-none ${getRoleBadgeStyle(displayRole)}`}>
                                  {getUserRoleLabel(displayRole, isEn)}
                                </span>
                              );
                            })()}
                            {(user.department_code || user.department_name) && (
                              <span
                                className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[9px] font-semibold border leading-none bg-sky-500/10 text-sky-600 dark:text-sky-400 border-sky-500/25 font-mono"
                                title={user.department_name || user.department_code}
                              >
                                <Building2 className="w-2.5 h-2.5 shrink-0 opacity-70" />
                                <span className="truncate max-w-[9rem] sm:max-w-[12rem]">{user.department_name || user.department_code}</span>
                              </span>
                            )}
                          </div>
                        </div>
                      </div>
                    </div>

                    {/* Persona & Preferensi Pribadi */}
                    <button
                      type="button"
                      onClick={() => {
                        setIsUserMenuOpen(false);
                        openSettings('persona');
                      }}
                      className="w-full flex items-center gap-2.5 px-3.5 py-2 text-xs font-medium text-content hover:bg-surface-hover transition-colors cursor-pointer text-left"
                      role="menuitem"
                    >
                      <Bot className="w-3.5 h-3.5 text-content-muted shrink-0" aria-hidden="true" />
                      <span className="truncate">{t('settings.tabPersona')}</span>
                    </button>

                    {/* SAP Login */}
                    <button
                      type="button"
                      onClick={() => {
                        setIsUserMenuOpen(false);
                        openSettings('sapCreds');
                      }}
                      className="w-full flex items-center gap-2.5 px-3.5 py-2 text-xs font-medium text-content hover:bg-surface-hover transition-colors cursor-pointer text-left"
                      role="menuitem"
                    >
                      <Server className="w-3.5 h-3.5 text-content-muted shrink-0" aria-hidden="true" />
                      <span className="truncate">{t('settings.tabSap') || 'SAP Login'}</span>
                    </button>

                    {/* Peringatan & Tugas Terjadwal (Scheduling) */}
                    <button
                      type="button"
                      onClick={() => {
                        setIsUserMenuOpen(false);
                        setIsScheduledTasksOpen(true);
                      }}
                      className="w-full flex items-center gap-2.5 px-3.5 py-2 text-xs font-medium text-content hover:bg-surface-hover transition-colors cursor-pointer text-left"
                      role="menuitem"
                    >
                      <Calendar className="w-3.5 h-3.5 text-content-muted shrink-0" aria-hidden="true" />
                      <span className="truncate">{t('scheduled.menuTitle') || t('scheduled.title')}</span>
                    </button>

                    {/* Ganti Bahasa (Langsung klik ganti) */}
                    <button
                      type="button"
                      onClick={() => {
                        setLanguage(language === 'id' ? 'en' : 'id');
                      }}
                      className="w-full flex items-center justify-between gap-2 px-3.5 py-2 text-xs font-medium text-content hover:bg-surface-hover transition-colors cursor-pointer text-left"
                      role="menuitem"
                      title={t('settings.tabLanguage')}
                    >
                      <div className="flex items-center gap-2.5 min-w-0">
                        <Globe className="w-3.5 h-3.5 text-content-muted shrink-0" aria-hidden="true" />
                        <span className="truncate">{t('settings.tabLanguage') || 'Bahasa'}</span>
                      </div>
                      <span className="text-[10px] px-2 py-0.5 rounded bg-surface-sunken border border-line/60 text-content-muted font-bold font-mono shrink-0 uppercase tracking-wider">
                        {language === 'id' ? 'ID' : 'EN'}
                      </span>
                    </button>

                    {/* Ganti Tema Tampilan */}
                    <button
                      type="button"
                      onClick={() => {
                        cycleTheme();
                      }}
                      className="w-full flex items-center justify-between gap-2 px-3.5 py-2 text-xs font-medium text-content hover:bg-surface-hover transition-colors cursor-pointer text-left"
                      role="menuitem"
                    >
                      <div className="flex items-center gap-2.5 min-w-0">
                        <ThemeIcon className="w-3.5 h-3.5 text-content-muted shrink-0" aria-hidden="true" />
                        <span className="truncate">{t('nav.theme')}</span>
                      </div>
                      <span className="text-[10px] px-1.5 py-0.5 rounded bg-surface-sunken text-content-muted capitalize shrink-0 font-medium font-mono">
                        {theme}
                      </span>
                    </button>

                    <div className="my-1 border-t border-line/60" />

                    {/* Keluar */}
                    <button
                      type="button"
                      onClick={() => {
                        setIsUserMenuOpen(false);
                        setConfirmLogoutOpen(true);
                      }}
                      className="w-full flex items-center gap-2.5 px-3.5 py-2 text-xs font-medium text-danger hover:bg-danger-soft transition-colors cursor-pointer text-left"
                      role="menuitem"
                    >
                      <LogOut className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                      <span>{t('sidebar.logout')}</span>
                    </button>
                  </div>
                )}
              </div>
            </div>
          )}
        </div>
      </aside>

      {/* ================= AREA CHAT UTAMA ================= */}
      <main className="flex-1 flex flex-col h-full bg-surface relative overflow-hidden min-w-0 max-w-full w-full">

        {activeTab !== 'dashboard' && (
        <header className="app-header pt-safe bg-transparent z-20 shrink-0 max-w-full">
          <div className="app-header-row mx-2 mt-2 sm:mx-4 sm:mt-3 h-12 sm:h-14 px-3 sm:px-5 flex items-center justify-between gap-2 sm:gap-3 max-w-full relative rounded-full border border-blue-100/90 dark:border-line bg-[#EAF3FF] dark:bg-surface-raised/90 dark:backdrop-blur-md shadow-sm dark:shadow-none">
            <div className="flex items-center gap-2 sm:gap-3 min-w-0 flex-1">
              <button
                onClick={() => setIsSidebarOpen(true)}
                className={`${compactLandscape ? '' : 'md:hidden'} p-2 rounded-xl text-content-muted hover:bg-surface-hover shrink-0 cursor-pointer`}
                aria-label={t('nav.openSidebarMenu')}
              >
                <Menu className="w-4 h-4" aria-hidden="true" />
              </button>

              <label htmlFor="sap-target" className="hidden sm:block text-sm text-content-muted shrink-0">
                {t('nav.sapSystem')}
              </label>
              {sapSubServers.length > 0 || sqlSubServers.length > 0 ? (
                <div className="relative min-w-0 max-w-[13rem] xs:max-w-[15.5rem] sm:max-w-[18.5rem]" ref={serverDropdownRef}>
                  <button
                    id="sap-target"
                    type="button"
                    onClick={() => {
                      const opening = !isServerDropdownOpen;
                      setIsServerDropdownOpen(opening);
                      if (opening && !isGuest) refreshMcpAccessTargets();
                    }}
                    className={`w-full flex items-center justify-between gap-1.5 sm:gap-2 px-2.5 sm:px-3 py-1.5 sm:py-2 rounded-full border text-xs sm:text-sm font-medium transition-all cursor-pointer bg-white/80 dark:bg-surface-sunken/90 hover:bg-white dark:hover:bg-surface-hover active:scale-[0.98] ${
                      isProductionTarget
                        ? 'border-danger/60 text-danger bg-danger-soft/20 shadow-xs shadow-danger/10'
                        : 'border-line text-content hover:border-line/80'
                    }`}
                    aria-label={t('nav.serverSelectAria')}
                    aria-expanded={isServerDropdownOpen}
                    aria-haspopup="listbox"
                  >
                    <div className="flex items-center gap-1.5 min-w-0 truncate">
                      {selectedServer ? (
                        <>
                          <span className={`w-2 h-2 rounded-full shrink-0 ${isProductionTarget ? 'bg-danger animate-pulse' : 'bg-emerald-500'}`} />
                          <span className={`px-1.5 py-0.2 rounded text-[9px] font-black uppercase tracking-wider shrink-0 ${
                            activeSystem === 'sql'
                              ? 'bg-blue-500/15 text-blue-400 border border-blue-500/30'
                              : 'bg-indigo-500/15 text-indigo-400 border border-indigo-500/30'
                          }`}>
                            {activeSystem.toUpperCase()}
                          </span>
                          <span className="truncate">{selectedServer.name}</span>
                        </>
                      ) : (
                        <>
                          <span className="w-2 h-2 rounded-full shrink-0 bg-amber-400/80 animate-pulse" />
                          <span className="truncate text-content-muted font-medium italic">
                            {t('nav.selectServer') || (language === 'en' ? 'Select Server' : 'Pilih Server')}
                          </span>
                        </>
                      )}
                    </div>
                    <div className="flex items-center gap-1 shrink-0">
                      {isProductionTarget && (
                        <span className="px-1 py-0.2 rounded text-[9px] font-extrabold uppercase bg-danger/15 text-danger border border-danger/30 leading-tight shrink-0">
                          PRD
                        </span>
                      )}
                      <ChevronDown className={`w-3.5 h-3.5 text-content-subtle transition-transform duration-200 ${isServerDropdownOpen ? 'rotate-180 text-accent' : ''}`} />
                    </div>
                  </button>

                  {/* Custom Connected Systems Hub Dropdown Menu */}
                  {hasMultipleTargets && isServerDropdownOpen && (
                    <div className="absolute left-0 top-[calc(100%+6px)] w-72 sm:w-84 bg-surface-raised/95 border border-line rounded-2xl shadow-2xl p-2.5 z-50 animate-fadeIn backdrop-blur-xl">
                      
                      {/* Header Dropdown */}
                      <div className="px-2 py-1 border-b border-line/60 mb-2.5 flex items-center justify-between">
                        <div className="flex items-center gap-1.5">
                          <Layers className="w-3.5 h-3.5 text-accent" />
                          <span className="text-[10px] font-bold uppercase tracking-wider text-content font-display">
                            {language === 'en' ? 'Target System & Server' : 'Sistem & Server Target'}
                          </span>
                        </div>
                        <span className="inline-flex items-center gap-1 text-[9px] font-semibold text-emerald-500 bg-emerald-500/10 px-2 py-0.5 rounded-full border border-emerald-500/20">
                          <span className="w-1.5 h-1.5 rounded-full bg-emerald-500 animate-pulse" /> Active Hub
                        </span>
                      </div>

                      {/* EQUAL SYSTEM SELECTOR: SAP ERP vs SQL DATABASE */}
                      <div className="grid grid-cols-2 gap-1.5 p-1 bg-surface-sunken rounded-xl mb-2.5 border border-line/50">
                        <button
                          type="button"
                          disabled={sapSubServers.length === 0}
                          onClick={() => setActiveDropdownTab('sap')}
                          className={`flex items-center justify-center gap-1.5 py-1.5 px-2 rounded-lg text-xs font-bold transition-all ${
                            sapSubServers.length === 0
                              ? 'opacity-40 cursor-not-allowed text-content-subtle bg-transparent'
                              : (activeDropdownTab || activeSystem || 'sap') === 'sap'
                              ? 'bg-surface text-accent shadow-xs border border-accent/30 cursor-pointer'
                              : 'text-content-muted hover:text-content cursor-pointer'
                          }`}
                          title={sapSubServers.length === 0 ? (language === 'en' ? 'No SAP ERP servers permitted' : 'Tidak ada akses ke server SAP') : 'SAP ERP'}
                        >
                          <Server className="w-3.5 h-3.5" />
                          <span>SAP ERP</span>
                          {sapSubServers.length === 0 && <Lock className="w-3 h-3 text-content-subtle shrink-0" />}
                        </button>
                        <button
                          type="button"
                          disabled={sqlSubServers.length === 0}
                          onClick={() => setActiveDropdownTab('sql')}
                          className={`flex items-center justify-center gap-1.5 py-1.5 px-2 rounded-lg text-xs font-bold transition-all ${
                            sqlSubServers.length === 0
                              ? 'opacity-40 cursor-not-allowed text-content-subtle bg-transparent'
                              : activeDropdownTab === 'sql'
                              ? 'bg-surface text-blue-400 shadow-xs border border-blue-500/30 cursor-pointer'
                              : 'text-content-muted hover:text-content cursor-pointer'
                          }`}
                          title={sqlSubServers.length === 0 ? (language === 'en' ? 'No SQL databases permitted' : 'Tidak ada akses ke database SQL') : 'SQL Database'}
                        >
                          <Database className="w-3.5 h-3.5" />
                          <span>SQL Database</span>
                          {sqlSubServers.length === 0 && <Lock className="w-3 h-3 text-content-subtle shrink-0" />}
                        </button>
                      </div>

                      {/* SERVER LIST SECTION (SAP 7 Servers OR SQL 8 Databases) */}
                      <div className="mb-2">
                        <div className="px-1.5 py-1 flex items-center justify-between text-[10px] font-bold uppercase tracking-wider text-content-subtle">
                          <span className="flex items-center gap-1">
                            {(activeDropdownTab || activeSystem || 'sap') === 'sql' ? (
                              <Database className="w-3 h-3 text-blue-400" />
                            ) : (
                              <Server className="w-3 h-3 text-indigo-400" />
                            )}
                            {language === 'en'
                              ? `Select ${((activeDropdownTab || activeSystem || 'sap')).toUpperCase()} Server`
                              : `Pilih Server ${((activeDropdownTab || activeSystem || 'sap')).toUpperCase()}`}
                          </span>
                          <span className="text-[9px] font-mono text-content-muted">
                            {(activeDropdownTab || activeSystem || 'sap') === 'sql' ? `${sqlSubServers.length} Database` : `${sapSubServers.length} Server`}
                          </span>
                        </div>
                        
                        <div className="max-h-52 overflow-y-auto space-y-1 overscroll-contain pr-0.5">
                          {/* Opsi Kosongkan / Lepas Server */}
                          {activeServer && (
                            <button
                              type="button"
                              onClick={() => {
                                handleServerChange('');
                                setIsServerDropdownOpen(false);
                              }}
                              className="w-full flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-xl text-xs font-medium transition-all text-left bg-surface-sunken/50 hover:bg-rose-500/10 text-rose-500 hover:text-rose-600 border border-transparent hover:border-rose-500/30 cursor-pointer mb-1"
                            >
                              <span className="truncate italic flex items-center gap-1.5 font-semibold">
                                <span className="w-1.5 h-1.5 rounded-full bg-rose-400" />
                                {language === 'en' ? 'None (No specific server)' : 'Tanpa Server (Hanya Chat Biasa)'}
                              </span>
                            </button>
                          )}
                          {(activeDropdownTab || activeSystem || 'sap') === 'sql' ? (
                            sqlSubServers.length > 0 ? (
                              sqlSubServers.map((srv) => {
                                const srvKey = srv.name || aliasOf(srv);
                                const isSelected = activeInstanceAlias === srvKey || activeInstanceAlias === srv.name;
                                const isPrd = Boolean(
                                  srv.production_warning ||
                                  srv.environment === 'production' ||
                                  srv.name?.toLowerCase()?.includes('prod') ||
                                  srv.name?.toLowerCase()?.includes('prd')
                                );
                                const accessEntry = lookupMcpAccessTarget(srv);
                                const isLocked = !accessEntry || accessEntry.accessState !== 'approved';
                                const isPending = accessEntry?.accessState === 'pending';
                                const isRejected = accessEntry?.accessState === 'rejected';
                                const isOffline = srv.state === 'offline' || srv.online === false;
                                return (
                                  <button
                                    key={srv.number ?? srvKey}
                                    type="button"
                                    onClick={() => {
                                      if (isLocked) {
                                        if (isPending) {
                                          showToast(t('mcp.statusPending'), 'info');
                                        } else if (accessEntry) {
                                          setAccessRequestModal({
                                            isOpen: true,
                                            target: {
                                              connectionId: accessEntry.connectionId,
                                              name: srv.name,
                                              serverType: 'sql',
                                            },
                                          });
                                        } else {
                                          showToast(t('mcp.requestFailed'), 'error');
                                        }
                                        return;
                                      }
                                      handleServerChange(`sql:${srvKey}`);
                                      setIsServerDropdownOpen(false);
                                    }}
                                    className={`w-full flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-xl text-xs font-medium transition-all text-left ${
                                      isLocked
                                        ? 'bg-surface-sunken/40 text-content-muted border border-transparent hover:border-amber-500/30'
                                        : isSelected
                                          ? isPrd
                                            ? 'bg-danger/15 text-danger font-bold border border-danger/30'
                                            : 'bg-blue-500/15 text-blue-400 font-bold border border-blue-500/30'
                                          : 'text-content hover:bg-surface-hover active:bg-surface-sunken border border-transparent'
                                    } cursor-pointer`}
                                  >
                                    <div className="flex items-center gap-2 min-w-0 truncate">
                                      <span className={`w-2 h-2 rounded-full shrink-0 ${isOffline ? 'bg-zinc-500' : isPrd ? 'bg-danger' : 'bg-emerald-500'}`} />
                                      <div className="min-w-0">
                                        <p className="truncate font-semibold text-xs leading-tight">{srv.name}</p>
                                        <p className="text-[10px] text-content-muted truncate mt-0.5">
                                          {srv.aliases && srv.aliases.length > 0 
                                            ? srv.aliases.join(', ') 
                                            : (srv.db_type ? srv.db_type.toUpperCase() : 'Database')}
                                          {srv.host ? ` • ${srv.host}` : ''}
                                        </p>
                                      </div>
                                    </div>
                                    <div className="flex items-center gap-1.5 shrink-0">
                                      {isLocked ? (
                                        <span className={`px-1.5 py-0.5 rounded text-[9px] font-bold uppercase flex items-center gap-1 leading-none ${
                                          isPending
                                            ? 'bg-amber-500/15 text-amber-500 border border-amber-500/30'
                                            : isRejected
                                            ? 'bg-danger/15 text-danger border border-danger/30'
                                            : 'bg-surface-sunken text-content-subtle border border-line'
                                        }`}>
                                          <Lock className="w-2.5 h-2.5" />
                                          {isPending ? t('mcp.statusPending') : isRejected ? t('mcp.statusRejected') : t('mcp.statusLocked')}
                                        </span>
                                      ) : (
                                        <>
                                          {isPrd && (
                                            <span className="px-1.5 py-0.5 rounded text-[9px] font-extrabold uppercase bg-danger/15 text-danger border border-danger/30 leading-none">
                                              PRD
                                            </span>
                                          )}
                                          {isSelected && (
                                            <Check className={`w-3.5 h-3.5 shrink-0 ${isPrd ? 'text-danger' : 'text-blue-400'}`} />
                                          )}
                                        </>
                                      )}
                                    </div>
                                  </button>
                                );
                              })
                            ) : (
                              <div className="py-6 text-center text-xs text-content-subtle italic flex flex-col items-center gap-1.5">
                                <Lock className="w-5 h-5 text-content-subtle/60" />
                                <span>{language === 'en' ? 'No SQL databases permitted' : 'Tidak ada koneksi SQL yang diizinkan'}</span>
                              </div>
                            )
                          ) : (
                            sapSubServers.length > 0 ? (
                              sapSubServers.map((srv) => {
                                const srvAlias = aliasOf(srv);
                                const isSelected = activeInstanceAlias === srvAlias;
                                const isPrd = Boolean(
                                  srv.production_warning ||
                                  srv.name?.toLowerCase()?.includes('prod') ||
                                  srv.sid?.toLowerCase()?.includes('prt') ||
                                  srv.sid?.toLowerCase()?.includes('trp')
                                );
                                const accessEntry = lookupMcpAccessTarget(srv);
                                const isLocked = !accessEntry || accessEntry.accessState !== 'approved';
                                const isPending = accessEntry?.accessState === 'pending';
                                const isRejected = accessEntry?.accessState === 'rejected';
                                return (
                                  <button
                                    key={srv.number ?? srvAlias}
                                    type="button"
                                    onClick={() => {
                                      if (isLocked) {
                                        if (isPending) {
                                          showToast(t('mcp.statusPending'), 'info');
                                        } else if (accessEntry) {
                                          setAccessRequestModal({
                                            isOpen: true,
                                            target: {
                                              connectionId: accessEntry.connectionId,
                                              name: srv.name,
                                              serverType: 'sap',
                                            },
                                          });
                                        } else {
                                          showToast(t('mcp.requestFailed'), 'error');
                                        }
                                        return;
                                      }
                                      handleServerChange(`sap:${srvAlias}`);
                                      setIsServerDropdownOpen(false);
                                    }}
                                    className={`w-full flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-xl text-xs font-medium transition-all text-left cursor-pointer ${
                                      isLocked
                                        ? 'bg-surface-sunken/40 text-content-muted border border-transparent hover:border-amber-500/30'
                                        : isSelected
                                          ? isPrd
                                            ? 'bg-danger/15 text-danger font-bold border border-danger/30'
                                            : 'bg-accent/15 text-accent font-bold border border-accent/30'
                                          : 'text-content hover:bg-surface-hover active:bg-surface-sunken border border-transparent'
                                    }`}
                                  >
                                    <div className="flex items-center gap-2 min-w-0 truncate">
                                      <span className={`w-2 h-2 rounded-full shrink-0 ${isPrd ? 'bg-danger' : 'bg-emerald-500'}`} />
                                      <div className="min-w-0">
                                        <p className="truncate font-semibold text-xs leading-tight">{srv.name}</p>
                                        <p className="text-[10px] text-content-muted truncate mt-0.5">
                                          {srv.sid || 'ECC 6.0'} • Client {srv.client || '130'}
                                        </p>
                                      </div>
                                    </div>
                                    <div className="flex items-center gap-1.5 shrink-0">
                                      {isLocked ? (
                                        <span className={`px-1.5 py-0.5 rounded text-[9px] font-bold uppercase flex items-center gap-1 leading-none ${
                                          isPending
                                            ? 'bg-amber-500/15 text-amber-500 border border-amber-500/30'
                                            : isRejected
                                            ? 'bg-danger/15 text-danger border border-danger/30'
                                            : 'bg-surface-sunken text-content-subtle border border-line'
                                        }`}>
                                          <Lock className="w-2.5 h-2.5" />
                                          {isPending ? t('mcp.statusPending') : isRejected ? t('mcp.statusRejected') : t('mcp.statusLocked')}
                                        </span>
                                      ) : (
                                        <>
                                          {isPrd && (
                                            <span className="px-1.5 py-0.5 rounded text-[9px] font-extrabold uppercase bg-danger/15 text-danger border border-danger/30 leading-none">
                                              {t('nav.productionWarning')}
                                            </span>
                                          )}
                                          {isSelected && (
                                            <Check className={`w-3.5 h-3.5 shrink-0 ${
                                              isPrd ? 'text-danger' : 'text-accent'
                                            }`} />
                                          )}
                                        </>
                                      )}
                                    </div>
                                  </button>
                                );
                              })
                            ) : (
                              <div className="py-6 text-center text-xs text-content-subtle italic flex flex-col items-center gap-1.5">
                                <Lock className="w-5 h-5 text-content-subtle/60" />
                                <span>{language === 'en' ? 'No SAP servers permitted' : 'Tidak ada server SAP yang diizinkan'}</span>
                              </div>
                            )
                          )}
                        </div>
                      </div>

                      {/* MULTI-MCP CONNECTOR SELECTOR */}
                      <div className="pt-2 border-t border-line/60">
                        <p className="px-1.5 py-0.5 text-[10px] font-bold uppercase tracking-wider text-content-subtle mb-1">
                          {t('mcp.multiHub')}
                        </p>
                        <div className="grid grid-cols-2 gap-1.5">
                          {[
                            { id: 'sap', label: t('mcp.enableSap'), icon: Server, color: 'text-indigo-400', allowed: sapSubServers.length > 0 },
                            { id: 'sql', label: t('mcp.enableSql'), icon: Database, color: 'text-blue-400', allowed: sqlSubServers.length > 0 },
                            { id: 'rag', label: t('mcp.enableRag'), icon: BookOpen, color: 'text-amber-400', allowed: mcpStatus?.rag?.allowed !== false },
                            { id: 'email', label: t('mcp.enableEmail'), icon: Mail, color: 'text-purple-400', allowed: mcpStatus?.email?.allowed !== false },
                          ].map(({ id, label, icon: Icon, color, allowed }) => {
                            const { approvedTarget, requestableTarget } = connectorAccess(id);
                            const isAccessLocked = !approvedTarget;
                            const isAccessPending = requestableTarget?.accessState === 'pending';
                            const connectorAllowed = allowed && !isAccessLocked;
                            const enabled = connectorAllowed && connectorConfig.enabled.includes(id);
                            return (
                              <button
                                key={id}
                                type="button"
                                disabled={!allowed}
                                aria-pressed={enabled}
                                aria-label={`${label}: ${enabled ? t('mcp.selected') : t('mcp.notSelected')}`}
                                onClick={() => {
                                  if (isAccessLocked) {
                                    if (isAccessPending) {
                                      showToast(t('mcp.statusPending'), 'info');
                                    } else if (requestableTarget) {
                                      setAccessRequestModal({ isOpen: true, target: requestableTarget });
                                    } else {
                                      showToast(t('mcp.requestFailed'), 'error');
                                    }
                                    return;
                                  }
                                  handleConnectorToggle(id);
                                }}
                                className={`flex items-center justify-between px-2.5 py-1.5 rounded-xl border text-xs transition-all ${
                                  !allowed
                                    ? 'bg-surface-sunken/30 border-line/30 opacity-50 cursor-not-allowed'
                                    : isAccessLocked
                                      ? 'bg-surface-sunken/40 border-amber-500/20 text-content-muted cursor-pointer'
                                      : enabled
                                        ? 'bg-accent/10 border-accent/40 text-content cursor-pointer'
                                        : 'bg-surface-sunken/60 border-line/60 text-content-muted hover:border-accent/30 cursor-pointer'
                                }`}
                              >
                                <span className="flex items-center gap-1.5 min-w-0">
                                  <Icon className={`w-3.5 h-3.5 shrink-0 ${color}`} />
                                  <span className="font-semibold text-[11px] truncate">{label}</span>
                                </span>
                                {!allowed || isAccessLocked ? (
                                  <Lock className="w-3 h-3 text-content-subtle shrink-0" />
                                ) : enabled ? (
                                  <Check className="w-3.5 h-3.5 text-emerald-400 shrink-0" />
                                ) : (
                                  <span className="w-3 h-3 rounded-full border border-content-subtle shrink-0" />
                                )}
                              </button>
                            );
                          })}
                        </div>
                      </div>

                    </div>
                  )}
                </div>
              ) : (
                <span className="text-xs sm:text-sm text-content-subtle italic">
                  {language === 'en' ? 'No permitted servers' : 'Tidak ada server yang diizinkan'}
                </span>
              )}
            </div>

            <div className="flex items-center gap-1 sm:gap-2 shrink-0">
              {!isGuest && <QuotaChip quota={kuota} />}
            </div>
          </div>
        </header>
        )}

        {/* Peringatan target produksi: query di sini menyentuh data SAP sungguhan. */}
        {isProductionTarget && (
          <div
            role="alert"
            className="bg-danger-soft border-b border-danger/40 px-4 sm:px-6 py-2 flex items-center gap-2 text-xs font-semibold text-danger shrink-0"
          >
            <AlertTriangle className="w-4 h-4 shrink-0" aria-hidden="true" />
            <span className="leading-snug">
              {language === 'en' ? (
                <>You are connected to the <strong>PRODUCTION</strong> system ({selectedServer?.name}). Queries will execute against real company data.</>
              ) : (
                <>Anda terhubung ke sistem <strong>PRODUKSI</strong> ({selectedServer?.name}). Setiap permintaan dijalankan terhadap data perusahaan yang sesungguhnya.</>
              )}
            </span>
          </div>
        )}

        {isGuest && (
          <div className="bg-warning-soft border-b border-warning/30 px-3 sm:px-6 py-1.5 sm:py-2 flex items-center justify-between gap-2 sm:gap-2.5 shrink-0">
            <div className="flex items-center gap-1.5 sm:gap-2 text-[11px] sm:text-xs font-semibold text-warning min-w-0">
              <ShieldAlert className="w-3.5 h-3.5 sm:w-4 sm:h-4 shrink-0" aria-hidden="true" />
              <span className="leading-tight sm:leading-snug truncate sm:whitespace-normal">
                <span className="sm:hidden">{t('sidebar.guestDescShort') || t('sidebar.guestDesc')}</span>
                <span className="hidden sm:inline">{t('sidebar.guestDesc')}</span>
              </span>
            </div>
            <button
              onClick={() => { setCustomLoginMsg(''); setIsLoginModalOpen(true); }}
              className="text-[11px] sm:text-xs font-bold bg-warning text-surface px-2.5 sm:px-3 py-1 sm:py-1.5 rounded-lg shrink-0 shadow-xs hover:brightness-110 active:scale-95 transition-all cursor-pointer whitespace-nowrap"
            >
              {t('sidebar.loginPrompt')}
            </button>
          </div>
        )}

        {/* Error ditampilkan sebagai komponen tersendiri, bukan gelembung chat palsu. */}
        {(error || currentSessionError) && (
          <div
            role="alert"
            className="bg-danger-soft border-b border-danger/40 px-4 sm:px-6 py-2.5 flex items-center justify-between gap-3"
          >
            <span className="flex items-center gap-2 text-xs font-semibold text-danger min-w-0">
              <AlertTriangle className="w-4 h-4 shrink-0" aria-hidden="true" />
              <span className="truncate">{(error || currentSessionError).message}</span>
            </span>
            <span className="flex items-center gap-2 shrink-0">
              {(error || currentSessionError).retry && (
                <button onClick={() => {
                  const r = (error || currentSessionError).retry;
                  setError(null);
                  setSessionErrorMap((prev) => ({ ...prev, [activeSessionKey]: null }));
                  r();
                }}
                  className="text-xs font-bold bg-danger text-surface px-3 py-1 rounded-lg cursor-pointer">
                  {language === 'en' ? 'Retry' : 'Coba lagi'}
                </button>
              )}
              <button onClick={() => {
                setError(null);
                setSessionErrorMap((prev) => ({ ...prev, [activeSessionKey]: null }));
              }} className="p-1 text-danger cursor-pointer" aria-label={t('common.close')}>
                <X className="w-3.5 h-3.5" aria-hidden="true" />
              </button>
            </span>
          </div>
        )}

        {!isGuest && <QuotaBanner quota={kuota} isDashboard={activeTab === 'dashboard'} />}

        {activeTab === 'dashboard' ? (
          <DashboardHome
            user={user}
            isSidebarOpen={isSidebarOpen}
            onOpenSidebar={() => setIsSidebarOpen(true)}
            onStartChat={(prompt) => {
              setActiveTab('chat');
              if (prompt) {
                handleSendMessage(prompt);
              } else {
                setTimeout(() => {
                  const textarea = document.querySelector('textarea');
                  if (textarea) textarea.focus();
                }, 50);
              }
            }}
            onSelectPrompt={(prompt) => {
              setActiveTab('chat');
              handleSendMessage(prompt);
            }}
            onLoadSession={(sessionId) => {
              loadSession(sessionId);
            }}
            recentSessions={sessions}
            connectorConfig={connectorConfig}
            onConnectorToggle={handleConnectorToggle}
            onServerChange={handleServerChange}
            activeServer={activeServer}
            sapSubServers={sapSubServers}
            sqlSubServers={sqlSubServers}
            mcpStatus={mcpStatus}
            connectorAccess={connectorAccess}
            lookupMcpAccessTarget={lookupMcpAccessTarget}
            mcpAccessTargets={mcpAccessTargets}
            onRefreshMcpAccessTargets={refreshMcpAccessTargets}
            onRequestAccess={(target) => setAccessRequestModal({ isOpen: true, target })}
          />
        ) : (
          <>
            <div
              ref={scrollContainerRef}
              onScroll={handleChatScroll}
              className="app-chat-scroll flex-1 overflow-y-auto overflow-x-hidden px-3 sm:px-8 py-4 sm:py-8 overscroll-contain max-w-full w-full relative"
              style={{ overscrollBehavior: 'contain', WebkitOverflowScrolling: 'touch', touchAction: 'pan-y' }}
            >
              <div ref={messagesContentRef} className="max-w-3xl mx-auto space-y-4 sm:space-y-6 min-w-0 max-w-full w-full overflow-hidden">
                {currentMessages.map((msg, index) => (
                  <ChatMessage
                    key={msg.id || `msg-${index}`}
                    message={msg}
                    tts={tts}
                    isLastAssistant={
                      !isCurrentLoading &&
                      msg.role === 'assistant' &&
                      index === currentMessages.length - 1
                    }
                    onBukaPanel={bukaPanel}
                    onSendMessage={handleSendMessage}
                    onRegenerate={
                      !isCurrentLoading &&
                      msg.role === 'assistant' &&
                      index === currentMessages.length - 1
                        ? handleRegenerate
                        : undefined
                    }
                    onEditMessage={
                      !isCurrentLoading &&
                      msg.role === 'user' &&
                      index >= currentMessages.length - 2
                        ? (msgId, text) => handleEditMessage(msg, text)
                        : undefined
                    }
                  />
                ))}

                {/* Tampilkan indikator proses berbasis checkpoint selama AI berpikir/memanggil tool */}
                {isCurrentLoading && !currentStream.trim() && (
                  <ThinkingIndicator
                    progress={currentProgress}
                    steps={currentSteps}
                    onStop={() => stopGeneration(activeSessionKey)}
                  />
                )}

                {isCurrentLoading && currentStream.trim() && (
                  <ChatMessage
                    message={{
                      role: 'assistant',
                      content: hidePendingArtifact(currentStream),
                      processSteps: currentSteps.filter((s) => s.status === 'done' && s.stage !== 'done'),
                    }}
                    isStreaming
                    tts={tts}
                  />
                )}

                {loadingSessionId === activeSessionKey && currentMessages.length === 0 && !isCurrentLoading && (
                  <div className="space-y-5 py-4 animate-pulse" aria-busy="true" aria-label={t('common.loading')}>
                    <div className="flex justify-end">
                      <div className="h-10 w-52 sm:w-64 rounded-3xl rounded-tr-sm bg-surface-sunken border border-line/60" />
                    </div>
                    <div className="flex items-start gap-3">
                      <div className="hidden sm:block w-8 h-8 rounded-xl bg-surface-sunken border border-line/60 shrink-0" />
                      <div className="flex-1 space-y-2.5 rounded-3xl bg-surface-raised/70 border border-line/60 p-4 sm:p-5">
                        <div className="h-3.5 w-3/4 rounded-full bg-surface-sunken" />
                        <div className="h-3.5 w-full rounded-full bg-surface-sunken" />
                        <div className="h-3.5 w-5/6 rounded-full bg-surface-sunken" />
                      </div>
                    </div>
                  </div>
                )}

                {currentMessages.length === 0 && !isCurrentLoading && loadingSessionId !== activeSessionKey && (
                  <ChatStarterHero
                    user={user}
                    onSelectPrompt={(promptText) => handleSendMessage(promptText)}
                  />
                )}

                <div ref={messagesEndRef} className="h-1" />
              </div>
            </div>

            {showScrollBottom && (
              <div className="pointer-events-none relative w-full max-w-3xl mx-auto">
                <button
                  type="button"
                  onClick={() => scrollToBottom(true)}
                  className="pointer-events-auto absolute right-3 sm:right-6 bottom-2 z-20 w-9 h-9 rounded-full bg-surface-raised/95 hover:bg-surface-hover border border-line shadow-lg text-content-secondary hover:text-accent flex items-center justify-center transition-all cursor-pointer active:scale-95 backdrop-blur-sm"
                  title={t('chat.scrollToBottom')}
                  aria-label={t('chat.scrollToBottom')}
                >
                  <ArrowDown className="w-4 h-4" aria-hidden="true" />
                </button>
              </div>
            )}

            <ChatInput
              user={user}
              isGuest={isGuest}
              activeConnectors={activeConnectorChips}
              onRequireLogin={() => {
                setCustomLoginMsg(t('login.requiredPrompt'));
                setIsLoginModalOpen(true);
              }}
              onSendMessage={handleSendMessage}
              isLoading={isCurrentLoading}
              modes={chatModesEnabled ? modesList : []}
              selectedMode={selectedMode}
              suggestions={dynamicSuggestions}
              onClearChat={createNewSession}
              onOpenScheduledTasks={() => setIsScheduledTasksOpen(true)}
              onSelectMode={(modeCode) => {
                setSelectedMode(modeCode);
                try {
                  localStorage.setItem('sap_chat_mode', modeCode);
                } catch {}
              }}
            />
          </>
        )}
      </main>

      <SidePanel isi={isiPanel} onTutup={tutupPanel} />

      <CommandPalette
        isOpen={isCommandPaletteOpen}
        onClose={() => setIsCommandPaletteOpen(false)}
        sessions={sessions}
        onSelectSession={(sid) => loadSession(sid)}
        onNewChat={createNewSession}
        onToggleTheme={cycleTheme}
        onOpenSettings={() => openSettings('persona')}
        currentTheme={theme}
      />

      {/* Modals */}
      <LoginModal
        isOpen={isLoginModalOpen}
        customMessage={customLoginMsg}
        onClose={!isGuest ? () => setIsLoginModalOpen(false) : undefined}
        onSuccess={(loggedInUser) => {
          setUser(loggedInUser);
          setActiveTab('dashboard');
          setIsSidebarOpen(false);
          setIsLoginModalOpen(false);
          setCustomLoginMsg('');
          fetchServers();
          fetchModes();
          if (loggedInUser?.concurrent_login_warning) {
            showToast(
              t('login.concurrentNoticeDesc', { count: loggedInUser.active_sessions_count || 1 }),
              'warning',
              {
                title: t('login.concurrentNoticeTitle'),
                badge: t('login.concurrentNoticeBadge'),
                devices: loggedInUser.active_devices || [],
                position: 'top-center',
                duration: 9000,
                action: (loggedInUser.role === 'superadmin' || (loggedInUser.roles || []).includes('superadmin')) ? {
                  label: t('login.concurrentReview'),
                  onClick: () => {
                    setIsAdminOpen(true);
                  }
                } : undefined
              }
            );
          }
        }}
      />

      <SettingsModal
        isOpen={isSettingsOpen}
        onClose={() => { setIsSettingsOpen(false); setSapCredentialIssue(null); }}
        user={user}
        sapCredentialIssue={sapCredentialIssue}
        initialTab={settingsTab}
        showToast={showToast}
      />

      <ScheduledTasksModal
        isOpen={isScheduledTasksOpen}
        onClose={() => setIsScheduledTasksOpen(false)}
      />

      <AdminDashboard
        isOpen={isAdminOpen}
        onClose={() => setIsAdminOpen(false)}
        user={user}
        onRefreshMcpServers={fetchServers}
        onRefreshModes={fetchModes}
      />


      <RequestAccessModal
        isOpen={accessRequestModal.isOpen}
        target={accessRequestModal.target}
        onClose={() => setAccessRequestModal({ isOpen: false, target: null })}
        onSubmit={async (connectionId, reason) => {
          await submitMcpAccessRequest(connectionId, reason);
          showToast(t('mcp.requestSent'), 'success');
          await refreshMcpAccessTargets();
        }}
      />

      {/* Confirmation Modal - Logout */}
      <ConfirmModal
        isOpen={confirmLogoutOpen}
        onClose={() => setConfirmLogoutOpen(false)}
        onConfirm={() => {
          setConfirmLogoutOpen(false);
          handleLogout();
        }}
        variant="logout"
        title={t('sidebar.logoutConfirmTitle')}
        message={t('sidebar.logoutConfirmMsg')}
        confirmText={t('sidebar.logout')}
        cancelText={t('common.cancel')}
      />

      {/* Confirmation Modal - Hapus Percakapan */}
      <ConfirmModal
        isOpen={deleteConfirmState.isOpen}
        onClose={() => {
          if (!deleteConfirmState.isLoading) {
            setDeleteConfirmState({ isOpen: false, sessionId: null, title: '', isLoading: false });
          }
        }}
        onConfirm={handleConfirmDeleteSession}
        isLoading={deleteConfirmState.isLoading}
        variant="danger"
        title={t('sidebar.deleteConfirmTitle')}
        message={t('sidebar.deleteConfirmMsg', { title: deleteConfirmState.title })}
        confirmText={t('common.delete')}
        cancelText={t('common.cancel')}
      />

      {/* Alert Modal - Sesi Diputuskan (Kick / Force Logout) */}
      <ConfirmModal
        isOpen={kickedModalInfo.isOpen}
        onClose={() => {
          setKickedModalInfo({ isOpen: false, reason: '' });
          setIsLoginModalOpen(true);
        }}
        onConfirm={() => {
          setKickedModalInfo({ isOpen: false, reason: '' });
          setIsLoginModalOpen(true);
        }}
        variant="warning"
        title={isEn ? 'Session Terminated' : 'Sesi Diputuskan'}
        message={kickedModalInfo.reason || (isEn ? 'Your session has been terminated by an Administrator.' : 'Sesi Anda telah diputuskan oleh Administrator.')}
        confirmText={isEn ? 'Sign In Again' : 'Login Kembali'}
        cancelText={t('common.close')}
      />

      {/* Toast Notification */}
      {toast && (
        <div
          role="alert"
          className={`fixed z-50 transition-all duration-300 ease-out ${
            toast.position === 'bottom-right'
              ? 'bottom-5 right-5 max-w-md w-full p-4 animate-in fade-in slide-in-from-bottom-5'
              : 'top-5 sm:top-7 left-1/2 -translate-x-1/2 w-[calc(100%-2rem)] max-w-xl animate-in fade-in slide-in-from-top-6'
          }`}
        >
          <div
            className={`relative overflow-hidden rounded-2xl shadow-2xl backdrop-blur-xl border p-4 sm:p-5 transition-all ${
              toast.type === 'warning'
                ? 'bg-surface/95 dark:bg-surface-raised/95 border-amber-500/40 text-content shadow-amber-500/10 ring-1 ring-amber-500/20'
                : toast.type === 'success'
                ? 'bg-surface/95 dark:bg-surface-raised/95 border-emerald-500/40 text-content shadow-emerald-500/10 ring-1 ring-emerald-500/20'
                : toast.type === 'error'
                ? 'bg-surface/95 dark:bg-surface-raised/95 border-rose-500/40 text-content shadow-rose-500/10 ring-1 ring-rose-500/20'
                : 'bg-surface/95 dark:bg-surface-raised/95 border-line text-content shadow-xl'
            }`}
          >
            {/* Elegant top ambient glow line */}
            <div
              className={`absolute top-0 left-0 right-0 h-[2px] bg-gradient-to-r ${
                toast.type === 'warning'
                  ? 'from-amber-500/0 via-amber-500 to-amber-500/0'
                  : toast.type === 'success'
                  ? 'from-emerald-500/0 via-emerald-500 to-emerald-500/0'
                  : toast.type === 'error'
                  ? 'from-rose-500/0 via-rose-500 to-rose-500/0'
                  : 'from-accent/0 via-accent to-accent/0'
              }`}
            />

            <div className="flex items-start gap-3.5">
              {/* Icon badge with glowing background */}
              <div
                className={`w-10 h-10 rounded-2xl flex items-center justify-center shrink-0 border shadow-2xs ${
                  toast.type === 'warning'
                    ? 'bg-amber-500/15 text-amber-500 dark:text-amber-400 border-amber-500/30'
                    : toast.type === 'success'
                    ? 'bg-emerald-500/15 text-emerald-500 dark:text-emerald-400 border-emerald-500/30'
                    : toast.type === 'error'
                    ? 'bg-rose-500/15 text-rose-500 dark:text-rose-400 border-rose-500/30'
                    : 'bg-surface-sunken text-accent border-line'
                }`}
              >
                {toast.type === 'warning' ? (
                  <ShieldAlert className="w-5 h-5 animate-pulse" />
                ) : toast.type === 'success' ? (
                  <Check className="w-5 h-5" />
                ) : toast.type === 'error' ? (
                  <AlertTriangle className="w-5 h-5" />
                ) : (
                  <Bell className="w-5 h-5" />
                )}
              </div>

              {/* Main Text Content */}
              <div className="flex-1 min-w-0 pt-0.5 space-y-1.5">
                <div className="flex items-center gap-2 flex-wrap">
                  {toast.badge && (
                    <span
                      className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-bold uppercase tracking-wider border ${
                        toast.type === 'warning'
                          ? 'bg-amber-500/15 text-amber-600 dark:text-amber-400 border-amber-500/30'
                          : 'bg-accent/15 text-accent border-accent/30'
                      }`}
                    >
                      <Sparkles className="w-2.5 h-2.5" />
                      <span>{toast.badge}</span>
                    </span>
                  )}
                  {toast.title && (
                    <h5 className="font-bold text-xs sm:text-sm text-content font-display tracking-tight">
                      {toast.title}
                    </h5>
                  )}
                </div>

                <p className="text-xs text-content-muted leading-relaxed">
                  {toast.message}
                </p>

                {/* Device Badges (if available) */}
                {Array.isArray(toast.devices) && toast.devices.length > 0 && (
                  <div className="flex items-center gap-1.5 flex-wrap pt-1">
                    <span className="text-[10px] font-semibold text-content-subtle">
                      {isEn ? 'Active on:' : 'Terdeteksi di:'}
                    </span>
                    {toast.devices.map((dev, idx) => (
                      <span
                        key={idx}
                        className="inline-flex items-center gap-1 px-2 py-0.5 rounded-lg text-[10px] font-mono font-medium bg-surface-sunken/80 border border-line text-content-secondary"
                      >
                        <Laptop className="w-3 h-3 text-amber-500 shrink-0" />
                        <span className="truncate max-w-[200px]">{dev}</span>
                      </span>
                    ))}
                  </div>
                )}

                {/* Action Buttons */}
                <div className="flex items-center gap-2 pt-2">
                  {toast.action && (
                    <button
                      type="button"
                      onClick={() => {
                        const cb = toast.action.onClick;
                        setToast(null);
                        cb?.();
                      }}
                      className="inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-xl text-xs font-bold bg-amber-500 hover:bg-amber-600 text-white shadow-xs transition-all cursor-pointer active:scale-95"
                    >
                      <span>{toast.action.label}</span>
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => setToast(null)}
                    className="inline-flex items-center justify-center px-3 py-1.5 rounded-xl text-xs font-semibold text-content-muted hover:text-content hover:bg-surface-sunken transition-all cursor-pointer"
                  >
                    <span>{t('login.concurrentDismiss')}</span>
                  </button>
                </div>
              </div>

              {/* Close Button */}
              <button
                type="button"
                onClick={() => setToast(null)}
                className="p-1.5 rounded-xl text-content-subtle hover:text-content hover:bg-surface-sunken transition-colors cursor-pointer shrink-0"
                aria-label={t('common.close')}
              >
                <X className="w-4 h-4" />
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

export default ChatLayout;
