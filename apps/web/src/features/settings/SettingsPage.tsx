import { useCallback, useEffect, useState } from 'react';
import { getHealth, getSfxModels, getSystem, getTtsVoices } from '../../lib/api';
import type { MusicBackend, SfxModelsResponse, SystemInfo, TtsVoicesResponse } from '../../lib/types';
import { ErrorNotice, PageHeading, useApp } from '../../app/App';

const ACESTEP_DEFAULT_URL = 'http://127.0.0.1:8001';
const MOSS_SFX_MODEL_ID = 'moss-sfx-2.0';
const DEMUCS_FALLBACK_HINT =
  "Demucs is not installed. Install it with 'pip install demucs' and put 'demucs' on PATH (or set OPENMUSIC_DEMUCS_PATH). OpenMusic Studio never bundles Demucs or its weights; the pretrained weights are research-only.";
const FFMPEG_FALLBACK_HINT =
  "FFmpeg isn't installed. Export to WAV still works; MP3 and stems need FFmpeg.";

const ACESTEP_UNAVAILABLE_HINT = [
  'Start the local server with uv run acestep-api (default http://127.0.0.1:8001).',
  'Switch the music backend to ACE-Step below or from Studio.',
  'Set OPENMUSIC_ACESTEP_WORKDIR to the ACE-Step directory (where uv run acestep-api runs).',
  'OpenMusic does not download weights or switch to mock mode automatically.',
].join(' ');

function ServiceStatus({
  loading,
  ready,
  readyLabel,
  missingLabel,
}: {
  loading: boolean;
  ready: boolean;
  readyLabel: string;
  missingLabel: string;
}) {
  return (
    <span className={`settings-state ${ready ? 'ready' : ''}`}>
      <span className="status-dot" />
      {loading ? 'Checking…' : ready ? readyLabel : missingLabel}
    </span>
  );
}

export function SettingsPage() {
  const { system: appSystem, health, project, saveProjectSettings, refreshHealth, switchMusicBackend } = useApp();
  const [commercialMode, setCommercialMode] = useState(true);
  const [enableRestricted, setEnableRestricted] = useState(false);
  const [allowNoncommercial, setAllowNoncommercial] = useState(false);
  const [annualRevenue, setAnnualRevenue] = useState('');
  const [mau, setMau] = useState('');
  const [country, setCountry] = useState('');
  const [connection, setConnection] = useState('');
  const [checking, setChecking] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);
  const [localSystem, setLocalSystem] = useState<SystemInfo | undefined>();
  const [sfxModels, setSfxModels] = useState<SfxModelsResponse>();
  const [ttsVoices, setTtsVoices] = useState<TtsVoicesResponse>();
  const [servicesLoading, setServicesLoading] = useState(true);
  const [backendAction, setBackendAction] = useState<'acestep' | 'mock' | null>(null);
  const [backendActionError, setBackendActionError] = useState('');

  const system = localSystem ?? appSystem;

  useEffect(() => {
    const settings = project?.settings ?? {};
    setCommercialMode(settings.commercial_mode !== false);
    setEnableRestricted(settings.enable_restricted_models === true);
    setAllowNoncommercial(settings.allow_noncommercial === true);
    setAnnualRevenue(settings.annual_revenue == null ? '' : String(settings.annual_revenue));
    setMau(settings.mau == null ? '' : String(settings.mau));
    setCountry(typeof settings.country === 'string' ? settings.country : '');
  }, [project?.id]);

  const refreshServices = useCallback(async () => {
    setServicesLoading(true);
    setBackendActionError('');
    try {
      const [systemResult, sfxResult, ttsResult] = await Promise.all([
        getSystem(),
        getSfxModels(),
        getTtsVoices(),
      ]);
      setLocalSystem(systemResult);
      setSfxModels(sfxResult);
      setTtsVoices(ttsResult);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not refresh local setup status.');
    } finally {
      setServicesLoading(false);
    }
  }, []);

  useEffect(() => {
    void refreshServices();
  }, [refreshServices]);

  const save = async () => {
    if (!project) { setError('Create or select a project before saving license preferences.'); return; }
    setSaving(true);
    setError('');
    try {
      await saveProjectSettings({
        ...project.settings,
        commercial_mode: commercialMode,
        enable_restricted_models: enableRestricted,
        allow_noncommercial: allowNoncommercial,
        annual_revenue: annualRevenue.trim() ? Number(annualRevenue) : 0,
        mau: mau.trim() ? Number(mau) : 0,
        country: country.trim(),
      });
      setSaved(true);
      window.setTimeout(() => setSaved(false), 1800);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not save project settings.');
    } finally {
      setSaving(false);
    }
  };

  const checkConnection = async () => {
    setChecking(true);
    setConnection('');
    setError('');
    try {
      const result = await getHealth();
      const music = result.backends?.music ?? 'unknown';
      const available = result.backends?.music_available;
      const suffix = music === 'acestep'
        ? available ? ' · ACE-Step reachable' : ' · ACE-Step selected but unreachable'
        : ' · mock music backend';
      setConnection(`Connected · ${music}${suffix}`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not connect to the local API.');
    } finally {
      setChecking(false);
    }
  };

  const changeBackend = async (music: MusicBackend) => {
    setBackendAction(music);
    setBackendActionError('');
    setError('');
    try {
      await switchMusicBackend(music);
      await refreshHealth();
      await refreshServices();
    } catch (cause) {
      setBackendActionError(cause instanceof Error ? cause.message : 'Could not change music backend.');
    } finally {
      setBackendAction(null);
    }
  };

  const clearPreferences = () => {
    if (!window.confirm('Clear local preferences and favorites from this browser? Your projects and generated audio will stay on disk.')) return;
    ['openmusic-favorites'].forEach((key) => window.localStorage.removeItem(key));
    setSaved(false);
  };

  const appVersion = health?.version || '1.0.0';
  const apiOrigin = window.location.origin;

  const musicBackend = health?.backends?.music;
  const aceStepSelected = musicBackend === 'acestep';
  const aceStepReachable = aceStepSelected && health?.backends?.music_available === true;
  const aceStepUrl = health?.backends?.music_url ?? ACESTEP_DEFAULT_URL;
  const aceStepError = health?.backends?.music_error;

  const mossModel = sfxModels?.items.find((item) => item.id === MOSS_SFX_MODEL_ID);
  const mossBackendActive = sfxModels?.backend === 'moss';
  const mossReachable = mossBackendActive && mossModel?.available === true;
  const mossHint = mossModel?.install_hint;

  const kokoroBackendActive = ttsVoices?.backend === 'kokoro';
  const kokoroReachable = kokoroBackendActive && ttsVoices?.available === true;
  const kokoroHint = ttsVoices?.install_hint;
  const kokoroDetail = ttsVoices?.detail;

  const ffmpegReady = system?.ffmpeg?.found === true;
  const ffmpegKnown = system?.ffmpeg !== undefined;
  const ffmpegHint = system?.video?.hint ?? (ffmpegKnown && !ffmpegReady ? FFMPEG_FALLBACK_HINT : null);

  const demucsReady = system?.demucs?.found === true;
  const demucsKnown = system?.demucs !== undefined;

  const toolStatusLoading = servicesLoading && !system;

  return (
    <div className="settings-page">
      <PageHeading eyebrow="YOUR LOCAL WORKSPACE" title="Settings" subtitle={project ? `Preferences for ${project.name}.` : 'Select a project to edit its preferences.'} actions={<button className="button primary save-settings" onClick={() => void save()} disabled={saving || !project}>{saving ? 'Saving…' : saved ? 'Saved ✓' : 'Save changes'}</button>} />
      {error && <ErrorNotice message={error} onDismiss={() => setError('')} />}
      <section className="settings-section">
        <div className="settings-section-title"><span className="settings-icon">⌂</span><div><h2>Local setup</h2><p>OpenMusic uses this computer for storage and generation. Status is probed from the local API—nothing is installed from this screen.</p></div></div>
        <div className="settings-panel">
          <div className="settings-row"><div><strong>Data directory</strong><small>Your projects and audio files</small></div><div className="settings-value"><code>{system?.data_dir ?? 'Waiting for local API…'}</code><button className="button subtle-button" disabled title="Opening local folders is available in the desktop package">Open folder</button></div></div>
          <div className="settings-row"><div><strong>Music API address</strong><small>Same-origin local connection through the app</small></div><div className="settings-value connection-setting"><code>{apiOrigin}</code><button className="button subtle-button" onClick={() => void checkConnection()} disabled={checking}>{checking ? 'Checking…' : 'Test connection'}</button></div></div>
          {connection && <div className="connection-result"><span className="status-dot online" />{connection}</div>}

          <div className="settings-row" data-service="acestep">
            <div><strong>ACE-Step</strong><small>Local music generation · loopback service</small></div>
            <div className="settings-value">
              <ServiceStatus
                loading={!health && servicesLoading}
                ready={aceStepReachable}
                readyLabel="Service reachable"
                missingLabel={aceStepSelected ? 'Selected · not reachable' : 'Mock backend active'}
              />
              <code>{aceStepUrl}</code>
              {!aceStepReachable && (
                <p className="settings-install-hint">
                  {!health
                    ? 'Waiting for the local API to report music backend status.'
                    : aceStepSelected
                      ? [ACESTEP_UNAVAILABLE_HINT, aceStepError ? `Details: ${aceStepError}` : ''].filter(Boolean).join(' ')
                      : `${ACESTEP_UNAVAILABLE_HINT} The music backend is currently set to mock for clearly labeled preview audio.`}
                </p>
              )}
              <div>
                <button className="button subtle-button" type="button" onClick={() => void refreshHealth().then(() => refreshServices())} disabled={servicesLoading || backendAction !== null}>Check ACE-Step</button>
                <button className="button subtle-button" type="button" onClick={() => void changeBackend('acestep')} disabled={backendAction !== null}>{backendAction === 'acestep' ? 'Selecting…' : 'Use ACE-Step backend'}</button>
                <button className="button subtle-button" type="button" onClick={() => void changeBackend('mock')} disabled={backendAction !== null}>{backendAction === 'mock' ? 'Selecting…' : 'Use mock backend'}</button>
              </div>
              {backendActionError && <p className="settings-install-hint" role="alert">{backendActionError}</p>}
            </div>
          </div>

          <div className="settings-row" data-service="moss">
            <div><strong>MOSS Sound Effect</strong><small>Optional SFX · local loopback service</small></div>
            <div className="settings-value">
              <ServiceStatus
                loading={!sfxModels && servicesLoading}
                ready={mossReachable}
                readyLabel="Service reachable"
                missingLabel={mossBackendActive ? 'MOSS backend · not reachable' : 'Mock SFX backend active'}
              />
              {mossReachable
                ? <code>{mossModel?.name ?? MOSS_SFX_MODEL_ID} · OPENMUSIC_MOSS_URL default http://127.0.0.1:8765</code>
                : (
                  <p className="settings-install-hint">
                    {!sfxModels
                      ? 'Waiting for the local API to probe MOSS availability.'
                      : mossHint ?? 'MOSS-SoundEffect is not installed or its local service is not running. Install the Apache-2.0 model, start its loopback service (GET /health), or use mock SFX for labeled previews.'}
                  </p>
                )}
            </div>
          </div>

          <div className="settings-row" data-service="kokoro">
            <div><strong>Kokoro TTS</strong><small>Optional narration · local loopback service</small></div>
            <div className="settings-value">
              <ServiceStatus
                loading={!ttsVoices && servicesLoading}
                ready={kokoroReachable}
                readyLabel="Service reachable"
                missingLabel={kokoroBackendActive ? 'Kokoro backend · not reachable' : ttsVoices?.mock ? 'Mock speech backend active' : 'Not reachable'}
              />
              {kokoroReachable
                ? <code>{ttsVoices?.model ?? 'kokoro-82m'} · {ttsVoices?.total ?? 0} voices · OPENMUSIC_KOKORO_URL default http://127.0.0.1:8300</code>
                : (
                  <p className="settings-install-hint">
                    {!ttsVoices
                      ? 'Waiting for the local API to probe Kokoro availability.'
                      : [kokoroHint, kokoroDetail ? `Details: ${kokoroDetail}` : ''].filter(Boolean).join(' ') || 'Kokoro-82M is not installed or its local TTS service is not running. Install the Apache-2.0 model and start the loopback service, or use mock speech for labeled previews.'}
                  </p>
                )}
            </div>
          </div>

          <div className="settings-row" data-service="ffmpeg">
            <div><strong>FFmpeg</strong><small>MP3/FLAC export, video, and stem tooling</small></div>
            <div className="settings-value">
              <ServiceStatus
                loading={toolStatusLoading}
                ready={ffmpegReady}
                readyLabel="Available"
                missingLabel={ffmpegKnown ? 'Not detected' : 'Checking…'}
              />
              {ffmpegReady
                ? <code>{system?.ffmpeg?.path}</code>
                : (
                  <p className="settings-install-hint">
                    {ffmpegHint ?? (toolStatusLoading ? 'Waiting for the local API to report tool status.' : 'WAV export works without FFmpeg.')}
                  </p>
                )}
            </div>
          </div>

          <div className="settings-row demucs-setting" data-service="demucs">
            <div><strong>Demucs</strong><small>Optional stem separation · Tier B, research-only weights</small></div>
            <div className="settings-value">
              <ServiceStatus
                loading={toolStatusLoading}
                ready={demucsReady}
                readyLabel="Available"
                missingLabel={demucsKnown ? 'Not detected' : 'Checking…'}
              />
              {demucsReady
                ? <code>{system?.demucs?.path}</code>
                : (
                  <p className="settings-install-hint">
                    {toolStatusLoading
                      ? 'Waiting for the local API to report tool status.'
                      : system?.demucs?.hint ?? DEMUCS_FALLBACK_HINT}
                  </p>
                )}
            </div>
          </div>

          <div className="settings-row">
            <div><strong>Refresh setup status</strong><small>Re-probe tools and loopback services through the local API</small></div>
            <button className="button subtle-button" type="button" onClick={() => void refreshServices()} disabled={servicesLoading}>{servicesLoading ? 'Refreshing…' : 'Refresh all'}</button>
          </div>

          <div className="settings-row"><div><strong>Compute</strong><small>Active hardware available to the backend</small></div><div className="settings-value"><span className="settings-state ready"><span className="status-dot online" />{system?.gpu?.name ?? 'CPU mode'}</span>{system?.gpu?.vram_gb ? <code>{system.gpu.vram_gb} GB VRAM</code> : <code>{health?.backends?.music ?? 'No backend status'}</code>}</div></div>
        </div>
      </section>
      <section className="settings-section">
        <div className="settings-section-title"><span className="settings-icon">⚖</span><div><h2>License preferences</h2><p>Restricted models stay off unless you explicitly enable them.</p></div></div>
        <div className="settings-panel">
          <div className="settings-row setting-toggle-row"><div><strong>Commercial mode</strong><small>Keep generation within commercially friendly license terms.</small></div><label className="toggle-label"><input type="checkbox" aria-label="Commercial mode" checked={commercialMode} onChange={(event) => setCommercialMode(event.target.checked)} /><span className="toggle-track"><i /></span><span><strong>{commercialMode ? 'On' : 'Off'}</strong></span></label></div>
          <div className="settings-row setting-toggle-row restricted-setting"><div><strong>Enable restricted models</strong><small>Show Tier B models and review their additional terms.</small></div><label className="toggle-label"><input type="checkbox" aria-label="Enable restricted models" checked={enableRestricted} onChange={(event) => setEnableRestricted(event.target.checked)} /><span className="toggle-track"><i /></span><span><strong>{enableRestricted ? 'On' : 'Off'}</strong></span></label></div>
          <div className="settings-row setting-toggle-row restricted-setting"><div><strong>Allow non-commercial licenses</strong><small>Allow models whose licenses restrict commercial use. Commercial mode must also be turned off.</small></div><label className="toggle-label"><input type="checkbox" aria-label="Allow non-commercial licenses" checked={allowNoncommercial} onChange={(event) => setAllowNoncommercial(event.target.checked)} /><span className="toggle-track"><i /></span><span><strong>{allowNoncommercial ? 'On' : 'Off'}</strong></span></label></div>
          <div className="license-fields"><label className="form-control"><span>Annual revenue <small>Optional · USD</small></span><input type="number" min="0" value={annualRevenue} onChange={(event) => setAnnualRevenue(event.target.value)} placeholder="Not specified" /></label><label className="form-control"><span>Monthly active users <small>Optional</small></span><input type="number" min="0" value={mau} onChange={(event) => setMau(event.target.value)} placeholder="Not specified" /></label><label className="form-control"><span>Country <small>Optional</small></span><input value={country} onChange={(event) => setCountry(event.target.value)} placeholder="Not specified" /></label></div>
        </div>
      </section>
      <section className="settings-section">
        <div className="settings-section-title"><span className="settings-icon">◌</span><div><h2>About this workspace</h2><p>Local environment details.</p></div></div>
        <div className="settings-panel about-panel"><div><span>Version</span><strong>{appVersion}</strong></div><div><span>Platform</span><strong>{system?.platform ?? '—'}</strong></div><div><span>Python</span><strong>{system?.python ?? '—'}</strong></div><div><span>Free disk</span><strong>{system?.disk_free_gb ? `${system.disk_free_gb.toFixed(1)} GB` : '—'}</strong></div><div><span>Backend</span><strong>{health?.backends?.music ?? 'Offline'}</strong></div></div>
      </section>
      <section className="preferences-danger"><div><strong>Clear browser preferences</strong><p>Resets favorites and saved interface settings. Your projects stay untouched.</p></div><button className="button danger-outline" onClick={clearPreferences}>Clear preferences</button></section>
      <footer className="settings-footer"><span>OPENMUSIC STUDIO · PREVIEW</span><span>Local-first by design</span></footer>
    </div>
  );
}