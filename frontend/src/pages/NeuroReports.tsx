import { useState } from "react";
import { del, fmtDate, get, Page, post, useLoad } from "../api";
import { useApp } from "../ctx";
import { Empty, ErrorBox, Field, Icon, Spinner, useAction, useToast } from "../ui";

interface NeuroReport {
  id: number; created_date: string; period_start: string; period_end: string;
  camera_groups: number[]; events_count: number; text: string;
}
interface Status { enabled: boolean; configured: boolean; annotate_events: boolean; embeddings: boolean; model: string }

/** Дата для <input type="datetime-local"> — локальное время. */
function toLocalInput(d: Date): string {
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

export default function NeuroReportsPage() {
  const { groups, can } = useApp();
  const run = useAction();
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const status = useLoad<Status>(() => get("/neuro/status/"), []);
  const reports = useLoad<Page<NeuroReport>>(() => get("/neuro/reports/"), []);
  const now = new Date();
  const [from, setFrom] = useState(toLocalInput(new Date(now.getTime() - 24 * 3600 * 1000)));
  const [to, setTo] = useState(toLocalInput(now));
  const [group, setGroup] = useState("");
  const [opened, setOpened] = useState<NeuroReport | null>(null);
  const editable = can("faceevent:change");

  const generate = async () => {
    const body = {
      period_start: new Date(from).toISOString(),
      period_end: new Date(to).toISOString(),
      camera_groups: group ? [Number(group)] : undefined,
    };
    setBusy(true);
    try {
      const r = (await post("/neuro/reports/", body)) as NeuroReport;
      reports.reload();
      setOpened(r);
      toast("Отчёт построен");
    } catch (e: any) {
      toast(e?.message ?? String(e), true);
    } finally {
      setBusy(false);
    }
  };
  const remove = async (id: number) => { if (await run(() => del(`/neuro/reports/${id}/`))) { reports.reload(); if (opened?.id === id) setOpened(null); } };

  if (status.loading) return <Spinner />;
  if (status.data && !status.data.configured) {
    return (
      <div className="panel col" style={{ maxWidth: 640 }}>
        <h2>Нейроотчёты</h2>
        <p className="muted">Нейромодель не настроена. Включите и настройте её в разделе <strong>Настройки → Общие → Нейромодули (ИИ)</strong>, затем вернитесь сюда.</p>
      </div>
    );
  }

  return (
    <div className="row" style={{ gap: 18, alignItems: "flex-start" }}>
      <div className="panel col" style={{ minWidth: 320, maxWidth: 360 }}>
        <h2>Построить отчёт</h2>
        <Field label="С"><input className="input" type="datetime-local" value={from} onChange={(e) => setFrom(e.target.value)} /></Field>
        <Field label="По"><input className="input" type="datetime-local" value={to} onChange={(e) => setTo(e.target.value)} /></Field>
        <Field label="Группа камер">
          <select className="input" value={group} onChange={(e) => setGroup(e.target.value)}>
            <option value="">Все</option>
            {groups.map((g) => <option key={g.id} value={g.id}>{g.name}</option>)}
          </select>
        </Field>
        <button className="btn primary" onClick={generate} disabled={!editable || busy}>{busy ? "Строю…" : "Построить отчёт"}</button>
        {!editable && <div className="muted small">Строить отчёты может оператор с правом изменения событий.</div>}

        <h2 style={{ marginTop: 18 }}>История</h2>
        {reports.error && <ErrorBox>{reports.error}</ErrorBox>}
        {reports.data && reports.data.results.length === 0 && <Empty>Отчётов пока нет</Empty>}
        <div className="col" style={{ gap: 6 }}>
          {reports.data?.results.map((r) => (
            <button key={r.id} className={`event${opened?.id === r.id ? " matched" : ""}`} onClick={() => setOpened(r)} style={{ textAlign: "left" }}>
              <div className="grow col" style={{ gap: 2 }}>
                <strong className="small">{fmtDate(r.period_start)} — {fmtDate(r.period_end)}</strong>
                <span className="small muted">{r.events_count} событий · построен {fmtDate(r.created_date)}</span>
              </div>
            </button>
          ))}
        </div>
      </div>

      <div className="panel col grow">
        {!opened ? <Empty>Выберите или постройте отчёт</Empty> : (
          <>
            <div className="spread">
              <h2>Отчёт за {fmtDate(opened.period_start)} — {fmtDate(opened.period_end)}</h2>
              {editable && <button className="btn" onClick={() => remove(opened.id)} title="Удалить отчёт"><Icon name="trash" /></button>}
            </div>
            <div className="small muted">{opened.events_count} событий · модель {status.data?.model}</div>
            <pre className="report-text" style={{ whiteSpace: "pre-wrap", margin: 0, fontFamily: "inherit" }}>{opened.text}</pre>
          </>
        )}
      </div>
    </div>
  );
}
