import { createContext, lazy, Suspense, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from 'react';
import { BrowserRouter, Link, NavLink, Navigate, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { createProject, getHealth, getModels, getProjects, getSystem, setMusicBackend as postMusicBackend, updateProject } from '../lib/api';
import type { Asset, HealthInfo, MusicBackend, MusicModel, Project, SystemInfo } from '../lib/types';
import { StudioPage } from '../features/studio/StudioPage';
import './styles.css';

const LibraryPage = lazy(() => import('../features/library/LibraryPage').then((module) => ({ default: module.LibraryPage })));
const ModelsPage = lazy(() => import('../features/models/ModelsPage').then((module) => ({ default: module.ModelsPage })));
const SettingsPage = lazy(() => import('../features/settings/SettingsPage').then((module) => ({ default: module.SettingsPage })));
const TrainingPage = lazy(() => import('../features/training/TrainingPage').then((module) => ({ default: module.TrainingPage })));
const SongWorkspace = lazy(() => import('../features/song/SongWorkspace').then((module) => ({ default: module.SongWorkspace })));
const VocalLabPage = lazy(() => import('../features/vocal/VocalLabPage').then((module) => ({ default: module.VocalLabPage })));
const SfxPage = lazy(() => import('../features/sfx/SfxPage').then((module) => ({ default: module.SfxPage })));
const NarratePage = lazy(() => import('../features/narrate/NarratePage').then((module) => ({ default: module.NarratePage })));
const VideoPage = lazy(() => import('../features/video/VideoPage').then((module) => ({ default: module.VideoPage })));

interface PlayerTrack {
  asset: Asset;
  title: string;
  version?: number;
}

interface AppContextValue {
  projects: Project[];
  projectId: string;
  project?: Project;
  models: MusicModel[];
  health?: HealthInfo;
  system?: SystemInfo;
  loadError?: string;
  allowRestricted: boolean;
  allowNoncommercial: boolean;
  setProjectId: (id: string) => void;
  openProjectDialog: () => void;
  addProject: (name: string) => Promise<Project>;
  saveProjectSettings: (settings: Record<string, unknown>) => Promise<void>;
  refreshProjects: () => Promise<void>;
  refreshModels: () => Promise<void>;
  refreshHealth: () => Promise<HealthInfo>;
  switchMusicBackend: (music: MusicBackend) => Promise<HealthInfo>;
  playerTrack?: PlayerTrack;
  isPlaying: boolean;
  playerTime: number;
  chooseTrack: (track: PlayerTrack, autoplay?: boolean) => void;
  togglePlayback: () => void;
  seekPlayback: (time: number) => void;
  audioElementRef: RefObject<HTMLAudioElement>;
}

const AppContext = createContext<AppContextValue | null>(null);

export function useApp(): AppContextValue {
  const value = useContext(AppContext);
  if (!value) throw new Error('useApp must be used inside the application shell.');
  return value;
}

export function App() {
  return (
    <BrowserRouter>
      <Application />
    </BrowserRouter>
  );
}

function Application() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [projectId, setProjectIdState] = useState(() => window.localStorage.getItem('openmusic-project') ?? '');
  const projectRevision = useRef(0);
  const modelsRevision = useRef(0);
  const [models, setModels] = useState<MusicModel[]>([]);
  const [health, setHealth] = useState<HealthInfo>();
  const [system, setSystem] = useState<SystemInfo>();
  const [loadError, setLoadError] = useState<string>();
  const [projectDialogOpen, setProjectDialogOpen] = useState(false);
  const [projectSaving, setProjectSaving] = useState(false);
  const [projectError, setProjectError] = useState('');
  const [playerTrack, setPlayerTrack] = useState<PlayerTrack>();
  const [isPlaying, setIsPlaying] = useState(false);
  const [audioTime, setAudioTime] = useState(0);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const navigate = useNavigate();

  const refreshProjects = useCallback(async () => {
    const items = await getProjects();
    projectRevision.current += 1;
    setProjects(items);
    setProjectIdState((current) => {
      const valid = items.some((project) => project.id === current);
      const next = valid ? current : items[0]?.id ?? '';
      window.localStorage.setItem('openmusic-project', next);
      return next;
    });
  }, []);

  const loadModelsForProject = useCallback((id: string) => {
    const modelRev = modelsRevision.current + 1;
    modelsRevision.current = modelRev;
    void getModels(id || undefined)
      .then((items) => {
        if (modelsRevision.current === modelRev) {
          setModels(items);
        }
      })
      .catch((error) => {
        if (modelsRevision.current === modelRev) {
          setLoadError(error instanceof Error ? error.message : 'Could not load models.');
        }
      });
  }, []);

  const refreshModels = useCallback(async () => {
    const revision = modelsRevision.current + 1;
    modelsRevision.current = revision;
    try {
      const items = await getModels(projectId || undefined);
      if (modelsRevision.current === revision) {
        setModels(items);
      }
    } catch (error) {
      if (modelsRevision.current === revision) {
        setLoadError(error instanceof Error ? error.message : 'Could not load models.');
      }
    }
  }, [projectId]);

  const refreshHealth = useCallback(async () => {
    const latest = await getHealth();
    setHealth(latest);
    return latest;
  }, []);

  const switchMusicBackend = useCallback(async (music: MusicBackend) => {
    const selected = await postMusicBackend(music);
    setHealth(selected);
    return refreshHealth();
  }, [refreshHealth]);

  useEffect(() => {
    const revisionAtLoad = projectRevision.current;
    const savedProjectId = window.localStorage.getItem('openmusic-project') ?? '';

    void Promise.allSettled([getProjects(), getHealth(), getSystem()]).then((results) => {
      const [projectResult, healthResult, systemResult] = results;
      let projectIdForModels = savedProjectId;
      if (projectResult.status === 'fulfilled') {
        if (projectRevision.current === revisionAtLoad) {
          setProjects(projectResult.value);
          const next = projectResult.value.some((item) => item.id === savedProjectId)
            ? savedProjectId
            : projectResult.value[0]?.id ?? '';
          setProjectIdState(next);
          window.localStorage.setItem('openmusic-project', next);
          projectIdForModels = next;
        } else {
          // Keep projects created or selected while the other startup requests were pending.
          setProjects((current) => {
            const currentIds = new Set(current.map((item) => item.id));
            return [...current, ...projectResult.value.filter((item) => !currentIds.has(item.id))];
          });
          const stored = window.localStorage.getItem('openmusic-project') ?? '';
          const next = stored || projectResult.value[0]?.id || '';
          setProjectIdState(next);
          window.localStorage.setItem('openmusic-project', next);
          projectIdForModels = next;
        }
      } else {
        setLoadError(projectResult.reason instanceof Error ? projectResult.reason.message : 'Could not load projects.');
      }
      loadModelsForProject(projectIdForModels);
      if (healthResult.status === 'fulfilled') setHealth(healthResult.value);
      if (systemResult.status === 'fulfilled') setSystem(systemResult.value);
    });
  }, [loadModelsForProject]);

  const setProjectId = useCallback((id: string) => {
    projectRevision.current += 1;
    setProjectIdState(id);
    window.localStorage.setItem('openmusic-project', id);
    loadModelsForProject(id);
  }, [loadModelsForProject]);

  const addProject = async (name: string) => {
    setProjectSaving(true);
    setProjectError('');
    try {
      const created = await createProject(name);
      setProjects((current) => [created, ...current]);
      setProjectId(created.id);
      setProjectDialogOpen(false);
      navigate('/');
      return created;
    } catch (error) {
      setProjectError(error instanceof Error ? error.message : 'Could not create project.');
      throw error;
    } finally {
      setProjectSaving(false);
    }
  };

  const saveProjectSettings = async (settings: Record<string, unknown>) => {
    const currentProject = projects.find((item) => item.id === projectId);
    if (!currentProject) throw new Error('Create or select a project before saving license preferences.');
    const updated = await updateProject(currentProject.id, { settings });
    projectRevision.current += 1;
    setProjects((current) => current.map((item) => item.id === updated.id ? { ...item, ...updated, settings: updated.settings ?? settings } : item));
  };

  const chooseTrack = (track: PlayerTrack, autoplay = false) => {
    setPlayerTrack(track);
    setAudioTime(0);
    setIsPlaying(autoplay);
  };

  const togglePlayback = () => setIsPlaying((current) => !current);
  const seekPlayback = (time: number) => {
    if (audioRef.current) audioRef.current.currentTime = time;
    setAudioTime(time);
  };

  const currentProject = projects.find((item) => item.id === projectId);
  const allowRestricted = currentProject?.settings?.enable_restricted_models === true;
  const allowNoncommercial = currentProject?.settings?.allow_noncommercial === true;
  const context = useMemo<AppContextValue>(() => ({
    projects,
    projectId,
    project: currentProject,
    models,
    health,
    system,
    loadError,
    allowRestricted,
    allowNoncommercial,
    setProjectId,
    openProjectDialog: () => { setProjectError(''); setProjectDialogOpen(true); },
    addProject,
    saveProjectSettings,
    refreshProjects,
    refreshModels,
    refreshHealth,
    switchMusicBackend,
    playerTrack,
    isPlaying,
    playerTime: audioTime,
    chooseTrack,
    togglePlayback,
    seekPlayback,
    audioElementRef: audioRef,
  }), [projects, projectId, models, health, system, loadError, currentProject, allowRestricted, allowNoncommercial, playerTrack, isPlaying, audioTime, refreshModels, refreshHealth, switchMusicBackend]);

  useEffect(() => {
    const audioNode = audioRef.current;
    if (!audioNode || !playerTrack) return;
    if (isPlaying) {
      void audioNode.play().catch(() => setIsPlaying(false));
    } else {
      audioNode.pause();
    }
  }, [playerTrack, isPlaying]);

  return (
    <AppContext.Provider value={context}>
      <div className="app-frame">
        <Sidebar onNewProject={() => { setProjectError(''); setProjectDialogOpen(true); }} />
        <div className="main-column">
          <Topbar />
          {loadError && <div className="global-api-warning" role="status"><span className="status-dot danger" /> {loadError}</div>}
          <main className={`page-content ${playerTrack ? 'has-player' : ''}`}>
            <Suspense fallback={<div className="route-loading" role="status">Loading page…</div>}>
              <Routes>
                <Route path="/" element={<StudioPage />} />
                <Route path="/library" element={<LibraryPage />} />
                <Route path="/training" element={<TrainingPage />} />
                <Route path="/models" element={<ModelsPage />} />
                <Route path="/settings" element={<SettingsPage />} />
                <Route path="/vocal" element={<VocalLabPage />} />
                <Route path="/sfx" element={<SfxPage />} />
                <Route path="/narrate" element={<NarratePage />} />
                <Route path="/video" element={<VideoPage />} />
                <Route path="/songs/:songId" element={<SongWorkspace />} />
                <Route path="*" element={<Navigate to="/" replace />} />
              </Routes>
            </Suspense>
          </main>
          {playerTrack && (
            <PlayerDock
              track={playerTrack}
              audioTime={audioTime}
              onTime={(time) => setAudioTime(time)}
              audioRef={audioRef}
              onClose={() => { setIsPlaying(false); setPlayerTrack(undefined); }}
            />
          )}
        </div>
        {projectDialogOpen && (
          <ProjectDialog
            busy={projectSaving}
            error={projectError}
            onClose={() => setProjectDialogOpen(false)}
            onCreate={(name) => addProject(name)}
          />
        )}
      </div>
    </AppContext.Provider>
  );
}

function Sidebar({ onNewProject }: { onNewProject: () => void }) {
  return (
    <aside className="sidebar">
      <Link className="brand" to="/" aria-label="OpenMusic Studio home">
        <span className="brand-mark"><span /></span>
        <span><strong>openmusic</strong><small>STUDIO</small></span>
      </Link>
      <div className="nav-section-label">WORKSPACE</div>
      <nav className="primary-nav" aria-label="Main navigation">
        <NavLink to="/" end className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}><span className="nav-icon">◉</span> Studio <kbd>⌘ 1</kbd></NavLink>
        <NavLink to="/library" className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}><span className="nav-icon">▤</span> Library <kbd>⌘ 2</kbd></NavLink>
        <NavLink to="/vocal" className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}><span className="nav-icon">♪</span> Vocal Lab</NavLink>
        <NavLink to="/sfx" className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}><span className="nav-icon">∿</span> Sound</NavLink>
        <NavLink to="/narrate" className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}><span className="nav-icon">⏺</span> Narration</NavLink>
        <NavLink to="/video" className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}><span className="nav-icon">▶</span> Video</NavLink>
        <NavLink to="/training" className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}><span className="nav-icon">⌁</span> Training</NavLink>
        <NavLink to="/models" className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}><span className="nav-icon">◈</span> Models <kbd>⌘ 3</kbd></NavLink>
        <NavLink to="/settings" className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}><span className="nav-icon">⚙</span> Settings <kbd>⌘ 4</kbd></NavLink>
      </nav>
      <div className="sidebar-rule" />
      <div className="sidebar-bottom">
        <div className="local-status"><span className="status-dot online" /><span><strong>Private workspace</strong><small>Running on this device</small></span></div>
        <button className="new-project-side" onClick={onNewProject}><span>＋</span> New project</button>
        <div className="sidebar-footer"><span className="footer-avatar">OM</span><span><strong>Local studio</strong><small>v1.0.0</small></span><span className="more-dots">···</span></div>
      </div>
    </aside>
  );
}

function Topbar() {
  const { projects, projectId, setProjectId, openProjectDialog, health, system } = useApp();
  const backend = health?.backends?.music ?? 'offline';
  const backendUnavailable = backend === 'acestep' && health?.backends?.music_available === false;
  const backendLabel = !health
    ? 'API offline'
    : backend === 'mock'
      ? 'Mock engine'
      : backend === 'acestep'
        ? backendUnavailable ? 'ACE-Step unavailable' : 'ACE-Step engine'
        : 'Music engine ready';
  const backendTitle = [
    `Music backend: ${backend}`,
    health?.backends?.music_url,
    health?.backends?.music_error,
  ].filter(Boolean).join('\n');
  return (
    <header className="topbar">
      <div className="project-picker">
        <span className="project-cube">▦</span>
        <select aria-label="Current project" value={projectId} onChange={(event) => setProjectId(event.target.value)}>
          {!projects.length && <option value="">No project selected</option>}
          {projects.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>
        <button className="icon-button compact" aria-label="Create project" title="Create project" onClick={openProjectDialog}>＋</button>
      </div>
      <div className="topbar-right">
        <div className="backend-chip" title={backendTitle}><span className={`status-dot ${!health || backendUnavailable ? 'danger' : backend === 'mock' || backend === 'acestep' ? 'online' : 'neutral'}`} /><span>{backendLabel}</span></div>
        <div className="device-chip"><span className="device-glyph">⌁</span><span>{system?.gpu?.name ?? 'CPU mode'}</span></div>
        <span className="topbar-divider" />
        <button className="help-button" title="Keyboard shortcuts">?</button>
        <span className="top-avatar">OM</span>
      </div>
    </header>
  );
}

function ProjectDialog({ busy, error, onClose, onCreate }: { busy: boolean; error: string; onClose: () => void; onCreate: (name: string) => Promise<Project> }) {
  const [name, setName] = useState('');
  const onSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!name.trim()) return;
    try { await onCreate(name.trim()); } catch { /* The shared dialog displays the error. */ }
  };
  return (
    <div className="modal-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <form className="modal-card" role="dialog" aria-modal="true" aria-labelledby="project-dialog-title" onSubmit={(event) => void onSubmit(event)}>
        <div className="modal-icon">▦</div>
        <button className="modal-close icon-button" type="button" aria-label="Close dialog" onClick={onClose}>×</button>
        <p className="eyebrow">A NEW SPACE</p>
        <h2 id="project-dialog-title">Create a project</h2>
        <p className="modal-copy">Keep your ideas and generated tracks together.</p>
        <label className="field-label" htmlFor="project-name">Project name</label>
        <input id="project-name" autoFocus maxLength={80} value={name} onChange={(event) => setName(event.target.value)} placeholder="e.g. Summer sketches" />
        {error && <div className="inline-error" role="alert">{error}</div>}
        <div className="modal-actions"><button type="button" className="button secondary" onClick={onClose} disabled={busy}>Cancel</button><button className="button primary" disabled={busy || !name.trim()}>{busy ? 'Creating…' : 'Create project'} <span>↗</span></button></div>
      </form>
    </div>
  );
}

function PlayerDock({ track, audioTime, onTime, audioRef, onClose }: { track: PlayerTrack; audioTime: number; onTime: (time: number) => void; audioRef: RefObject<HTMLAudioElement>; onClose: () => void }) {
  const { isPlaying, togglePlayback } = useApp();
  const duration = track.asset.duration_s ?? 0;
  const percent = duration > 0 ? Math.min((audioTime / duration) * 100, 100) : 0;
  return (
    <div className="player-dock">
      <audio
        ref={audioRef}
        src={`/api/assets/${encodeURIComponent(track.asset.id)}/file`}
        preload="metadata"
        onTimeUpdate={(event) => onTime(event.currentTarget.currentTime)}
        onEnded={() => togglePlayback()}
        aria-label={`Audio player: ${track.title}`}
      />
      <div className="player-track-cover"><span>◉</span></div>
      <div className="player-track-info"><strong>{track.title}</strong><small>{track.version ? `Version ${track.version}` : 'OpenMusic Studio'}</small></div>
      <div className="player-controls">
        <button className="player-skip" aria-label="Previous track" disabled>‹</button>
        <button className="player-play" aria-label={isPlaying ? 'Pause' : 'Play'} onClick={togglePlayback}>{isPlaying ? 'Ⅱ' : '▶'}</button>
        <button className="player-skip" aria-label="Next track" disabled>›</button>
      </div>
      <div className="player-progress"><span className="mono">{formatTime(audioTime)}</span><div className="player-trackline"><span style={{ width: `${percent}%` }} /></div><span className="mono">{formatTime(duration)}</span></div>
      <div className="player-volume">◖ ▬▬</div>
      <button className="icon-button player-close" aria-label="Close player" onClick={onClose}>×</button>
    </div>
  );
}

function formatTime(seconds: number): string {
  const value = Math.max(0, Math.floor(seconds));
  return `${Math.floor(value / 60)}:${String(value % 60).padStart(2, '0')}`;
}

export function GenerationNotice({ status, stage, progress, onCancel, busy, backend }: { status: string; stage?: string; progress?: number; onCancel: () => void; busy: boolean; backend?: string }) {
  const isAcestep = backend === 'acestep';
  const progressValue = Math.max(0, Math.min(progress ?? 0, 100));
  const progressUnavailable = isAcestep && progressValue === 0 && (status === 'running' || stage === 'downloading');
  const estimated = isAcestep && status === 'running' && progressValue > 0;
  const label = status === 'queued' ? 'Queued' : status === 'running' ? humanStage(stage, isAcestep) : status === 'succeeded' ? 'Done' : status;
  const statusCopy = estimated ? 'Progress is estimated from ACE-Step task timing' : progressUnavailable ? 'Progress is unavailable for this ACE-Step task' : status === 'queued' || status === 'running' ? 'Your track is taking shape' : status === 'succeeded' ? 'Your song is ready' : 'Generation stopped';
  let footCopy = humanStage(stage, isAcestep);
  if (status === 'succeeded') footCopy = 'Saved to your Library';
  else if (status === 'cancelled' && isAcestep) footCopy = 'The ACE-Step task may continue on the backend.';
  else if (status === 'cancelled') footCopy = 'Mock generation stopped.';
  else if (progressUnavailable) footCopy = 'Progress unavailable';
  return (
    <div className="generation-card" aria-live="polite">
      <div className="generation-card-top"><span className="generation-icon">♫</span><div className="generation-status"><strong>{label}</strong><small>{statusCopy}</small></div>{status === 'queued' || status === 'running' ? <button className="button cancel-button" onClick={onCancel} disabled={busy}>{busy ? 'Cancelling…' : 'Cancel'}</button> : null}</div>
      <div className="progress-track" role="progressbar" aria-label={estimated ? 'Estimated generation progress' : 'Generation progress'} aria-valuetext={progressUnavailable ? 'Progress unavailable' : estimated ? `Estimated ${progressValue}%` : `${progressValue}%`} aria-valuemin={0} aria-valuemax={100} aria-valuenow={progressUnavailable ? undefined : progressValue}><span style={{ width: `${progressValue}%` }} /></div>
      <div className="generation-foot"><span>{footCopy}</span><span className="mono">{progressUnavailable ? '—' : estimated ? `Est. ${progressValue}%` : `${progressValue}%`}</span></div>
    </div>
  );
}

function humanStage(stage?: string, isAcestep = false): string {
  if (isAcestep) {
    const realStages: Record<string, string> = { queued: 'Queued', running: 'Running', downloading: 'Downloading result', done: 'Done' };
    if (!stage) return 'Running';
    return realStages[stage] ?? (stage === 'failed' || stage === 'cancelled' ? stage : 'Running');
  }
  const map: Record<string, string> = { queued: 'Queued', planning: 'Planning arrangement', diffusion: 'Generating audio', decoding: 'Decoding', downloading: 'Downloading result', done: 'Done' };
  return stage ? map[stage] ?? stage : 'Preparing';
}

export function ErrorNotice({ message, details, onDismiss }: { message: string; details?: string; onDismiss?: () => void }) {
  const copy = async () => { await navigator.clipboard?.writeText([message, details].filter(Boolean).join('\n')); };
  return (
    <div className="error-notice" role="alert"><span className="error-mark">!</span><div><strong>Something needs attention</strong><p>{message}</p>{details && <details><summary>Details</summary><pre>{details}</pre></details>}</div><div className="error-actions"><button className="text-button" onClick={() => void copy()}>Copy details</button>{onDismiss && <button className="icon-button" aria-label="Dismiss error" onClick={onDismiss}>×</button>}</div></div>
  );
}

export function PageHeading({ eyebrow, title, subtitle, actions }: { eyebrow: string; title: string; subtitle?: string; actions?: ReactNode }) {
  return <div className="page-heading"><div><p className="eyebrow">{eyebrow}</p><h1>{title}</h1>{subtitle && <p className="page-subtitle">{subtitle}</p>}</div>{actions && <div className="heading-actions">{actions}</div>}</div>;
}

export function LicenseBadge({ license, tier }: { license: string; tier?: string }) {
  return <span className="license-badge"><span className="badge-mark">✓</span>{license}{tier ? <span className="tier-tag">TIER {tier}</span> : null}</span>;
}

export function EmptyState({ icon, title, message, action }: { icon: string; title: string; message: string; action?: ReactNode }) {
  return <div className="empty-state"><div className="empty-icon">{icon}</div><h2>{title}</h2><p>{message}</p>{action}</div>;
}

export function ErrorFallback({ message }: { message: string }) {
  const location = useLocation();
  return <div className="api-offline-card"><div className="offline-icon">⌁</div><h2>Can't reach the local API</h2><p>{message}</p><p>Start the OpenMusic backend and try again.</p><Link className="button secondary" to={location.pathname}>Retry</Link></div>;
}

export { ProjectDialog };
