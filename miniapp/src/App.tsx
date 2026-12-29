import { useCallback, useEffect, useRef, useState } from "react";

import { apiClient } from "./api/client";
import { BottomNav, type AppTab } from "./components/BottomNav";
import { CardsPage } from "./pages/CardsPage";
import { DictionaryPage } from "./pages/DictionaryPage";
import { SettingsPage } from "./pages/SettingsPage";
import { StatsPage } from "./pages/StatsPage";
import { getTelegramInitData } from "./telegram";
import { ThemeProvider, useTheme } from "./theme/ThemeProvider";

const TAB_TITLES: Record<AppTab, string> = {
  stats: "Тренажер німецької",
  cards: "Тренування слів",
  dictionary: "Тренажер німецької",
  settings: "Тренажер німецької",
};

const TAB_SUBTITLES: Record<AppTab, string> = {
  stats: "Прогрес за шкалою B1 та рекомендації для повторення",
  cards: "Повторення слів і правопису за інтервалами FSRS",
  dictionary: "Особистий словник, імпорт та синхронізація слів",
  settings: "Оформлення, параметри навчання та щоденні нагадування",
};

function AppShell() {
  const { setThemeMode } = useTheme();
  const [activeTab, setActiveTab] = useState<AppTab>("stats");
  const [visitedTabs, setVisitedTabs] = useState<ReadonlySet<AppTab>>(
    () => new Set<AppTab>(["stats"]),
  );
  const userChangedThemeRef = useRef(false);
  const hasTelegramAuth = getTelegramInitData() !== null;

  useEffect(() => {
    if (!hasTelegramAuth) {
      return;
    }

    let cancelled = false;
    apiClient
      .getMe()
      .then((profile) => {
        if (!cancelled && !userChangedThemeRef.current) {
          setThemeMode(profile.theme);
        }
      })
      .catch(() => {
        // Keep cached/local theme when backend is unavailable.
      });

    return () => {
      cancelled = true;
    };
  }, [hasTelegramAuth, setThemeMode]);

  const handleUserThemeChange = useCallback(() => {
    userChangedThemeRef.current = true;
  }, []);

  const handleSelectTab = useCallback((tab: AppTab) => {
    setActiveTab(tab);
    setVisitedTabs((prev) => {
      if (prev.has(tab)) {
        return prev;
      }
      const next = new Set(prev);
      next.add(tab);
      return next;
    });
  }, []);

  return (
    <div className="app-layout">
      <main className="app-shell">
        <header className="app-header">
          <h1 className="app-title">{TAB_TITLES[activeTab]}</h1>
          <p className="app-subtitle">{TAB_SUBTITLES[activeTab]}</p>
        </header>

        {visitedTabs.has("stats") ? (
          <div
            className="tab-panel"
            data-tab="stats"
            hidden={activeTab !== "stats"}
          >
            <StatsPage isActive={activeTab === "stats"} />
          </div>
        ) : null}
        {visitedTabs.has("cards") ? (
          <div
            className="tab-panel"
            data-tab="cards"
            hidden={activeTab !== "cards"}
          >
            <CardsPage
              isActive={activeTab === "cards"}
              onNavigateToDictionary={() => handleSelectTab("dictionary")}
            />
          </div>
        ) : null}
        {visitedTabs.has("dictionary") ? (
          <div
            className="tab-panel"
            data-tab="dictionary"
            hidden={activeTab !== "dictionary"}
          >
            <DictionaryPage isActive={activeTab === "dictionary"} />
          </div>
        ) : null}
        {visitedTabs.has("settings") ? (
          <div
            className="tab-panel"
            data-tab="settings"
            hidden={activeTab !== "settings"}
          >
            <SettingsPage onUserThemeChange={handleUserThemeChange} />
          </div>
        ) : null}
      </main>

      <BottomNav activeTab={activeTab} onSelectTab={handleSelectTab} />
    </div>
  );
}

export default function App() {
  return (
    <ThemeProvider>
      <AppShell />
    </ThemeProvider>
  );
}
