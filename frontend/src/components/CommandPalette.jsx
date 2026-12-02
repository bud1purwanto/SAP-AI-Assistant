import React, { useEffect, useMemo, useRef, useState } from 'react';
import { MessageSquare, Moon, Plus, Search, Settings, Sun, X } from 'lucide-react';
import { useLanguage } from '../hooks/useLanguage';

/**
 * Command Palette ringan (Ctrl+K / ⌘K) untuk mencari riwayat chat atau menjalankan
 * perintah cepat dengan navigasi keyboard penuh.
 */
const CommandPalette = ({
  isOpen,
  onClose,
  sessions = [],
  onSelectSession,
  onNewChat,
  onToggleTheme,
  onOpenSettings,
  currentTheme = 'light',
}) => {
  const { t, language } = useLanguage();
  const [query, setQuery] = useState('');
  const [activeIndex, setActiveIndex] = useState(0);
  const inputRef = useRef(null);

  useEffect(() => {
    if (!isOpen) return undefined;
    setQuery('');
    setActiveIndex(0);
    const timer = setTimeout(() => inputRef.current?.focus(), 20);
    return () => clearTimeout(timer);
  }, [isOpen]);

  const commands = useMemo(() => ([
    {
      id: 'cmd-new-chat',
      kind: 'command',
      label: t('cmdk.newChat'),
      Icon: Plus,
      action: () => {
        onNewChat?.();
        onClose?.();
      },
    },
    {
      id: 'cmd-toggle-theme',
      kind: 'command',
      label: t('cmdk.toggleTheme'),
      Icon: currentTheme === 'dark' ? Sun : Moon,
      action: () => {
        onToggleTheme?.();
        onClose?.();
      },
    },
    {
      id: 'cmd-open-settings',
      kind: 'command',
      label: t('cmdk.openSettings'),
      Icon: Settings,
      action: () => {
        onOpenSettings?.();
        onClose?.();
      },
    },
  ]), [t, currentTheme, onNewChat, onToggleTheme, onOpenSettings, onClose]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    const matchingCommands = commands.filter((c) => !q || c.label.toLowerCase().includes(q));
    const matchingSessions = (Array.isArray(sessions) ? sessions : [])
      .filter((s) => {
        const title = (s.title || (language === 'en' ? 'AI Chat' : 'Obrolan AI')).toLowerCase();
        return !q || title.includes(q);
      })
      .slice(0, 12)
      .map((s) => {
        const sid = s.session_id || s.id;
        return {
          id: `sess-${sid}`,
          kind: 'session',
          label: s.title || (language === 'en' ? 'AI Chat' : 'Obrolan AI'),
          Icon: MessageSquare,
          action: () => {
            onSelectSession?.(sid);
            onClose?.();
          },
        };
      });
    return {
      commands: matchingCommands,
      sessions: matchingSessions,
      all: [...matchingCommands, ...matchingSessions],
    };
  }, [query, commands, sessions, language, onSelectSession, onClose]);

  useEffect(() => {
    setActiveIndex(0);
  }, [query]);

  useEffect(() => {
    if (!isOpen) return undefined;
    const onKeyDown = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        onClose?.();
      } else if (e.key === 'ArrowDown') {
        e.preventDefault();
        setActiveIndex((prev) => (filtered.all.length > 0 ? (prev + 1) % filtered.all.length : 0));
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        setActiveIndex((prev) =>
          filtered.all.length > 0 ? (prev - 1 + filtered.all.length) % filtered.all.length : 0,
        );
      } else if (e.key === 'Enter') {
        const item = filtered.all[activeIndex];
        if (item) {
          e.preventDefault();
          item.action();
        }
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [isOpen, filtered.all, activeIndex, onClose]);

  if (!isOpen) return null;

  let runningIdx = -1;

  return (
    <div
      className="fixed inset-0 z-50 bg-black/55 backdrop-blur-xs flex items-start justify-center pt-[12vh] px-3 sm:px-4 animate-fadeIn"
      onClick={() => onClose?.()}
      role="dialog"
      aria-modal="true"
      aria-label={t('cmdk.placeholder')}
    >
      <div
        className="w-full max-w-lg rounded-2xl bg-surface-raised border border-line shadow-2xl overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center gap-2.5 px-3.5 py-3 border-b border-line">
          <Search className="w-4 h-4 text-content-muted shrink-0" aria-hidden="true" />
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder={t('cmdk.placeholder')}
            className="flex-1 bg-transparent text-sm text-content placeholder:text-content-subtle outline-none min-w-0"
          />
          <button
            type="button"
            onClick={() => onClose?.()}
            className="p-1 rounded-lg text-content-subtle hover:text-content hover:bg-surface-hover transition-colors cursor-pointer"
            aria-label={t('table.close')}
          >
            <X className="w-4 h-4" aria-hidden="true" />
          </button>
        </div>

        <div className="max-h-[55vh] overflow-y-auto p-2 space-y-2 [scrollbar-width:thin]">
          {filtered.all.length === 0 ? (
            <div className="py-8 text-center text-xs text-content-muted">
              {t('cmdk.noResults')}
            </div>
          ) : (
            <>
              {filtered.commands.length > 0 && (
                <div>
                  <p className="px-2.5 py-1 text-[10px] font-bold uppercase tracking-wider text-content-subtle">
                    {t('cmdk.quickCommands')}
                  </p>
                  {filtered.commands.map((item) => {
                    runningIdx += 1;
                    const idx = runningIdx;
                    const Icon = item.Icon;
                    const active = idx === activeIndex;
                    return (
                      <button
                        key={item.id}
                        type="button"
                        onClick={item.action}
                        onMouseEnter={() => setActiveIndex(idx)}
                        className={`w-full flex items-center gap-2.5 px-3 py-2 rounded-xl text-xs sm:text-sm text-left transition-colors cursor-pointer ${
                          active ? 'bg-accent/15 text-accent font-semibold' : 'text-content hover:bg-surface-hover'
                        }`}
                      >
                        <Icon className="w-4 h-4 shrink-0" aria-hidden="true" />
                        <span className="truncate">{item.label}</span>
                      </button>
                    );
                  })}
                </div>
              )}

              {filtered.sessions.length > 0 && (
                <div>
                  <p className="px-2.5 py-1 text-[10px] font-bold uppercase tracking-wider text-content-subtle">
                    {t('cmdk.recentChats')}
                  </p>
                  {filtered.sessions.map((item) => {
                    runningIdx += 1;
                    const idx = runningIdx;
                    const Icon = item.Icon;
                    const active = idx === activeIndex;
                    return (
                      <button
                        key={item.id}
                        type="button"
                        onClick={item.action}
                        onMouseEnter={() => setActiveIndex(idx)}
                        className={`w-full flex items-center gap-2.5 px-3 py-2 rounded-xl text-xs sm:text-sm text-left transition-colors cursor-pointer ${
                          active ? 'bg-accent/15 text-accent font-semibold' : 'text-content-secondary hover:bg-surface-hover'
                        }`}
                      >
                        <Icon className="w-4 h-4 shrink-0 opacity-75" aria-hidden="true" />
                        <span className="truncate">{item.label}</span>
                      </button>
                    );
                  })}
                </div>
              )}
            </>
          )}
        </div>

        <div className="px-3.5 py-2 border-t border-line/70 bg-surface-sunken/60 flex items-center justify-between text-[11px] text-content-subtle">
          <span>{t('cmdk.shortcutHint')}</span>
          <span className="font-mono">{t('cmdk.escClose')}</span>
        </div>
      </div>
    </div>
  );
};

export default CommandPalette;
