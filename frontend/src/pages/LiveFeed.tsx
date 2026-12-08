import { useEffect, useState } from "react";
import { useT, Lang } from "../i18n";
import { colorForSlot } from "../playerColors";
import GameIcon from "../components/GameIcon";
import LoadingScreen, { markConnected } from "../components/LoadingScreen";
import { FeedItem, isFeedReady, subscribeFeed } from "../liveFeedStore";

type Kind = FeedItem["kind"];
const KINDS: Kind[] = ["check", "hint", "goal", "death"];
const KIND_LABEL: Record<Kind, string> = {
  check: "live.tab.checks",
  hint: "live.tab.hints",
  goal: "live.tab.goals",
  death: "live.tab.deaths",
};

export default function LiveFeed() {
  const { t, lang } = useT();
  const [items, setItems] = useState<FeedItem[]>([]);
  const [selected, setSelected] = useState<Set<Kind>>(new Set(KINDS));
  const [ready, setReady] = useState(isFeedReady());

  // The socket subscription itself lives in LiveFeedCollector; this just reads its buffer.
  useEffect(() => subscribeFeed((its) => {
    setItems(its);
    setReady(isFeedReady());
  }), []);

  useEffect(() => {
    if (ready) markConnected();
  }, [ready]);

  if (!ready) return <LoadingScreen />;

  const allSelected = selected.size === KINDS.length;
  const visible = allSelected ? items : items.filter((i) => selected.has(i.kind));
  const toggle = (k: Kind) =>
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(k)) next.delete(k);
      else next.add(k);
      return next;
    });

  return (
    <div className="mx-auto max-w-[1200px] px-4 sm:px-6 py-12">
      <header className="border-b hair pb-8">
        <div className="text-caption-up uppercase text-primary">{t("live.kicker")}</div>
        <h1 className="mt-2 text-display-sm sm:text-display-md text-ink">{t("live.title")}</h1>
        <p className="mt-2 text-body-sm text-slate">{t("live.intro")}</p>
      </header>

      <div className="mt-8 flex flex-wrap gap-3" role="group" aria-label={t("live.title")}>
        <PillTab active={allSelected} onClick={() => setSelected(new Set(KINDS))}>{t("live.tab.all")}</PillTab>
        {KINDS.map((k) => (
          <PillToggle key={k} checked={selected.has(k)} onChange={() => toggle(k)}>{t(KIND_LABEL[k])}</PillToggle>
        ))}
      </div>

      <div className="mt-6 rounded-lg border hair bg-canvas transition-colors duration-300">
        <ul className="divide-y hair-soft">
          {visible.map((it) => (
            <FeedRow key={it.id} item={it} lang={lang} t={t} />
          ))}
          {visible.length === 0 && (
            <li className="px-4 py-12 text-center text-body-sm text-stone">{t("live.empty")}</li>
          )}
        </ul>
      </div>
    </div>
  );
}

function FeedRow({ item, lang, t }: { item: FeedItem; lang: Lang; t: (k: string, v?: Record<string, string | number>) => string }) {
  const when = formatWhen(item.ts, lang);
  if (item.kind === "check") {
    return (
      <li className="flex flex-wrap items-center gap-2 px-4 py-3 text-body-sm">
        <GameIcon game={item.finderGame} size={18} />
        <span className={`font-medium ${colorForSlot(item.finder)}`}>{item.finder}</span>
        <span className="text-steel">{t("live.row.found")}</span>
        <span className="text-ink font-medium">{item.item}</span>
        <LocationChip name={item.location} />
        {item.recv !== item.finder && (
          <>
            <span className="text-steel">{t("live.row.for")}</span>
            <GameIcon game={item.recvGame} size={18} />
            <span className={`font-medium ${colorForSlot(item.recv)}`}>{item.recv}</span>
          </>
        )}
        <span className="ml-auto shrink-0 text-caption text-steel tabular-nums">{when}</span>
      </li>
    );
  }
  if (item.kind === "hint") {
    return (
      <li className="flex flex-wrap items-center gap-2 px-4 py-3 text-body-sm">
        <span className="inline-flex h-5 items-center rounded-pill bg-card-gray px-2 text-caption-up uppercase text-steel">
          {t("live.row.hint_tag")}
        </span>
        <span className="text-ink font-medium">{item.item}</span>
        <span className="text-steel">{t("live.row.hint_for")}</span>
        <span className={`font-medium ${colorForSlot(item.recv)}`}>{item.recv}</span>
        <span className="text-steel">{t("live.row.in")}</span>
        <span className={`font-medium ${colorForSlot(item.finder)}`}>{item.finder}</span>
        <LocationChip name={item.location} />
        <span className="ml-auto shrink-0 text-caption text-steel tabular-nums">{when}</span>
      </li>
    );
  }
  if (item.kind === "death") {
    return (
      <li className="flex flex-wrap items-center gap-2 px-4 py-3 text-body-sm">
        <span className="inline-flex h-5 items-center rounded-pill bg-card-peach px-2 text-caption-up uppercase text-semantic-error">
          {t("live.row.death_tag")}
        </span>
        {item.game && <GameIcon game={item.game} size={18} />}
        <span className={`font-medium ${colorForSlot(item.name)}`}>{item.name}</span>
        <span className="text-steel">{t("live.row.died")}</span>
        {item.cause && <LocationChip name={item.cause} />}
        <span className="ml-auto shrink-0 text-caption text-steel tabular-nums">{when}</span>
      </li>
    );
  }
  return (
    <li className="flex flex-wrap items-center gap-2 px-4 py-3 text-body-sm">
      <span className="inline-flex h-5 items-center rounded-pill bg-card-mint px-2 text-caption-up uppercase text-brand-green">
        {t("live.row.goal_tag")}
      </span>
      {item.game && <GameIcon game={item.game} size={18} />}
      <span className={`font-medium ${colorForSlot(item.name)}`}>{item.name}</span>
      <span className="text-steel">{t("live.row.goaled")}</span>
      <span className="ml-auto shrink-0 text-caption text-steel tabular-nums">{when}</span>
    </li>
  );
}

function LocationChip({ name }: { name: string }) {
  return (
    <span className="inline-flex max-w-full items-center truncate rounded-md bg-surface px-2 py-0.5 font-mono text-caption text-slate">
      {name}
    </span>
  );
}

const DAY_MS = 24 * 60 * 60 * 1000;

function formatWhen(epochSeconds: number, lang: string): string {
  const locale = lang === "fr" ? "fr-FR" : "en-US";
  const date = new Date(epochSeconds * 1000);
  if (Date.now() - date.getTime() > DAY_MS) {
    // Older than a day: show the date, drop the seconds.
    return date.toLocaleString(locale, {
      day: "numeric",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
    });
  }
  return date.toLocaleTimeString(locale, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function PillTab({ active, onClick, children }: { active: boolean; onClick: () => void; children: React.ReactNode }) {
  return (
    <button
      onClick={onClick}
      className={`h-10 rounded-pill border px-5 text-body-sm font-medium transition-colors ${
        active ? "bg-primary text-white border-primary" : "border-hairline text-ink hover:bg-surface"
      }`}
    >
      {children}
    </button>
  );
}

function PillToggle({ checked, onChange, children }: { checked: boolean; onChange: () => void; children: React.ReactNode }) {
  return (
    <label
      className={`inline-flex h-10 cursor-pointer select-none items-center rounded-pill border px-5 text-body-sm font-medium transition-colors focus-within:ring-2 focus-within:ring-primary ${
        checked ? "bg-primary text-white border-primary" : "border-hairline text-ink hover:bg-surface"
      }`}
    >
      <input type="checkbox" className="sr-only" checked={checked} onChange={onChange} />
      {children}
    </label>
  );
}
