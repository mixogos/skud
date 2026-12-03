import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { get, Page } from "../api";
import { useApp } from "../ctx";
import { Empty, ErrorBox, Modal, Spinner } from "../ui";

interface Camera {
  id: number; name: string; group_id: number; state: string; state_message: string;
  fps: number; width: number; height: number; active: boolean;
}

const STATES: Record<string, [string, string]> = {
  DISABLED: ["выключена", ""], CONNECTING: ["подключение", "warn"], ONLINE: ["на связи", "ok"], ERROR: ["нет связи", "bad"],
};

export default function MonitorPage() {
  const { groupById } = useApp();
  const [cameras, setCameras] = useState<Camera[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [bigId, setBigId] = useState<number | null>(null);

  // Список и состояния камер обновляются сами, чтобы плитки оживали при подключении.
  useEffect(() => {
    let alive = true;
    const load = () => get<Page<Camera>>("/cameras/", { external_detector: false }).then(
      (p) => { if (alive) { setCameras(p.results); setError(null); } },
      (e) => { if (alive) setError(e.message); },
    );
    load();
    const timer = setInterval(load, 4000);
    return () => { alive = false; clearInterval(timer); };
  }, []);

  const big = bigId != null ? cameras?.find((c) => c.id === bigId) ?? null : null;

  return (
    <section>
      <div className="toolbar">
        <div className="grow">
          <h2>Онлайн-видео</h2>
          <div className="small muted">Живое изображение со всех камер. Видео идёт, пока камера «на связи». Нажмите на плитку, чтобы открыть крупно и выбрать разметку.</div>
        </div>
      </div>
      <ErrorBox>{error}</ErrorBox>
      {!cameras && !error && <Spinner />}
      {cameras && (cameras.length === 0
        ? <Empty>Камер нет. Добавьте камеру в разделе <Link to="/videos">«Источники видео»</Link>.</Empty>
        : <div className="monitor-grid">
            {cameras.map((c) => (
              <Tile key={c.id} cam={c} groupName={groupById.get(c.group_id)?.name} onOpen={() => setBigId(c.id)} />
            ))}
          </div>)}
      {big && <BigView cam={big} groupName={groupName(groupById, big)} onClose={() => setBigId(null)} />}
    </section>
  );
}

type Overlays = { faces: boolean; geometry: boolean; silhouettes: boolean };
const LAYERS: [keyof Overlays, string, string][] = [
  ["faces", "Лица", "Рамки распознанных лиц"],
  ["geometry", "Геометрия", "Скелет позы: суставы и связи"],
  ["silhouettes", "Силуэты", "Прямоугольник вокруг каждого человека"],
];
const OVERLAYS_KEY = "monitor-overlays";

function loadOverlays(): Overlays {
  try {
    const saved = JSON.parse(localStorage.getItem(OVERLAYS_KEY) || "");
    return { faces: !!saved.faces, geometry: !!saved.geometry, silhouettes: !!saved.silhouettes };
  } catch {
    return { faces: true, geometry: false, silhouettes: false };
  }
}

/** Крупный вид камеры: выбор разметки (лица / геометрия / силуэты) поверх живого видео. */
function BigView({ cam, groupName, onClose }: { cam: Camera; groupName?: string; onClose: () => void }) {
  const [overlays, setOverlays] = useState<Overlays>(loadOverlays);
  const toggle = (key: keyof Overlays) =>
    setOverlays((o) => {
      const next = { ...o, [key]: !o[key] };
      try { localStorage.setItem(OVERLAYS_KEY, JSON.stringify(next)); } catch { /* приватный режим */ }
      return next;
    });
  return (
    <Modal wide onClose={onClose} title={<span>{cam.name}{groupName && <span className="muted small"> · {groupName}</span>}</span>}>
      <div className="monitor-layers">
        <span className="small muted">Показывать:</span>
        {LAYERS.map(([key, label, hint]) => (
          <button key={key} type="button" title={hint}
            className={`layer-btn ${overlays[key] ? "on" : ""}`} onClick={() => toggle(key)}>
            {label}
          </button>
        ))}
      </div>
      <div className="monitor-screen big"><Feed cam={cam} overlays={overlays} /></div>
      <div className="small muted" style={{ marginTop: 8 }}>
        {cam.state === "ONLINE" ? `${cam.width}×${cam.height}, ${cam.fps.toFixed(0)} кадр/с` : (STATES[cam.state]?.[0] ?? cam.state)}
      </div>
    </Modal>
  );
}

function groupName(groupById: Map<number, { name: string }>, cam: Camera): string | undefined {
  return groupById.get(cam.group_id)?.name;
}

/** Живой кадр: пока камера «на связи», браузер держит открытым MJPEG-поток в теге img.
 * overlays задаёт разметку (лица/геометрия/силуэты); без неё — чистое видео (плитки). */
function Feed({ cam, overlays }: { cam: Camera; overlays?: Overlays }) {
  const imgRef = useRef<HTMLImageElement>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => setFailed(false), [cam.state]);

  const online = cam.state === "ONLINE" && !failed;
  const query = overlays
    ? (Object.keys(overlays) as (keyof Overlays)[]).filter((k) => overlays[k]).map((k) => `${k}=true`).join("&")
    : "";
  const src = online ? `/cameras/${cam.id}/mjpeg/${query ? "?" + query : ""}` : "";

  // MJPEG в <img>: при смене потока (другая разметка, переподключение) сначала ОБРЫВАЕМ прежнее
  // соединение, сняв src. Иначе Chromium/WebView2 держит старые multipart-потоки открытыми, они
  // копятся до лимита соединений с хостом — и новый поток «висит» чёрным. removeAttribute не
  // вызывает событие error (в отличие от src="").
  useEffect(() => {
    const img = imgRef.current;
    if (!img) return;
    img.removeAttribute("src");
    if (src) img.src = src;
    return () => img.removeAttribute("src");
  }, [src]);

  if (online) {
    return <img ref={imgRef} className="monitor-video" alt={`Видео с камеры «${cam.name}»`} onError={() => setFailed(true)} />;
  }
  const label = failed ? "нет сигнала" : STATES[cam.state]?.[0] ?? cam.state;
  return (
    <div className="feed-off">
      <div>{label}</div>
      {cam.state_message && <div className="small" style={{ marginTop: 4, maxWidth: 300 }}>{cam.state_message}</div>}
    </div>
  );
}

function Tile({ cam, groupName, onOpen }: { cam: Camera; groupName?: string; onOpen: () => void }) {
  const [label, tone] = STATES[cam.state] ?? [cam.state, ""];
  return (
    <button className="monitor-tile" onClick={onOpen} title="Открыть крупно">
      <div className="monitor-screen"><Feed cam={cam} /></div>
      <div className="monitor-cap spread">
        <span className="ellipsis"><strong>{cam.name}</strong>{groupName && <span className="muted small"> · {groupName}</span>}</span>
        <span className="row" style={{ gap: 6, flex: "none" }}>
          {cam.state === "ONLINE" && <span className="mono small muted">{cam.fps.toFixed(0)} к/с</span>}
          <span className={`badge ${tone}`}>{label}</span>
        </span>
      </div>
    </button>
  );
}
