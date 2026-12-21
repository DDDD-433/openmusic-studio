import { useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { cancelGeneration, createPreset, createSong, getPresets, getSong, watchGeneration } from '../../lib/api';
import type { Generation, MusicBackend, PersonaPresetData, Preset, PresetKind, PresetParams, StylePresetData } from '../../lib/types';
import { ErrorNotice, GenerationNotice, LicenseBadge, PageHeading, useApp } from '../../app/App';

type Mode = 'idea' | 'custom';
const ACESTEP_DOCS_URL = 'https://github.com/ace-step/ACE-Step-1.5';
const ACESTEP_MODEL_IDS = new Set(['ace-step-1.5', 'ace-step-1.5-xl']);

const STARTER_PROJECT = 'Studio walkthrough';
const STARTER_PROMPT = 'Soft electric piano over a swung drum groove, with a mellow bassline and no vocals.';

type SavePresetKind = 'style' | 'persona' | 'lyrics';

interface AppliedPreset {
  name: string;
  kind: PresetKind;
  reference?: boolean;
}

export function StudioPage() {
  const { project, addProject, loadError, openProjectDialog, models, allowRestricted, allowNoncommercial, health, refreshHealth, switchMusicBackend } = useApp();
  const [mode, setMode] = useState<Mode>('idea');
  const [prompt, setPrompt] = useState('');
  const [lyrics, setLyrics] = useState('');
  const [instrumental, setInstrumental] = useState(false);
  const [modelId, setModelId] = useState('');
  const [duration, setDuration] = useState(30);
  const [bpm, setBpm] = useState('');
  const [key, setKey] = useState('');
  const [seed, setSeed] = useState('');
  const [thinking, setThinking] = useState(true);
  const [variants, setVariants] = useState(2);
  const [advanced, setAdvanced] = useState(false);
  const [starterBusy, setStarterBusy] = useState(false);
  const [starterError, setStarterError] = useState('');
  const [focusStarter, setFocusStarter] = useState(false);
  const promptInput = useRef<HTMLTextAreaElement>(null);
  const [generation, setGeneration] = useState<Generation>();
  const [songId, setSongId] = useState('');
  const [busy, setBusy] = useState(false);
  const [cancelBusy, setCancelBusy] = useState(false);
  const [backendAction, setBackendAction] = useState<'checking' | MusicBackend | null>(null);
  const [backendActionError, setBackendActionError] = useState('');
  const [error, setError] = useState<{ message: string; details?: string }>();
  const [presets, setPresets] = useState<Preset[]>([]);
  const [presetSaveKind, setPresetSaveKind] = useState<SavePresetKind | null>(null);
  const [presetName, setPresetName] = useState('');
  const [presetBusy, setPresetBusy] = useState(false);
  const [presetError, setPresetError] = useState('');
  const [appliedPreset, setAppliedPreset] = useState<AppliedPreset>();
  const [referenceAssetId, setReferenceAssetId] = useState<string | null>(null);
  const [personaWarning, setPersonaWarning] = useState('');
  const stopWatching = useRef<(() => void) | null>(null);
  const navigate = useNavigate();

  const mockMode = health?.backends?.music === 'mock';
  const showStarter = mockMode && !loadError && !prompt && !lyrics && !referenceAssetId;
  const aceStepMode = health?.backends?.music === 'acestep';
  const aceStepUnavailable = aceStepMode && health?.backends?.music_available === false;
  const backendReady = !aceStepUnavailable;
  const maxVariants = Math.max(1, Math.min(8, health?.backends?.music_capabilities?.max_variants ?? 8));
  const availableModels = useMemo(() => models.filter((item) => {
    if ((item.task ?? 'music') !== 'music') return false;
    const aceStepModel = ACESTEP_MODEL_IDS.has(item.id);
    const availableLocally = mockMode || (aceStepMode ? aceStepModel : item.installed);
    const settings = project?.settings ?? {};
    const commercial = settings.commercial_mode !== false;
    const licenseAllows = item.license.commercial_ok || (!commercial && allowNoncommercial);
    const revenue = Number(settings.annual_revenue ?? 0);
    const mau = Number(settings.mau ?? 0);
    const country = String(settings.country ?? '').toLowerCase();
    const withinRevenue = !commercial || item.license.revenue_cap_usd == null || revenue < item.license.revenue_cap_usd;
    const withinMau = !commercial || item.license.mau_cap == null || mau < item.license.mau_cap;
    const inTerritory = !country || !item.license.territory_exclusions?.some((value) => value.toLowerCase() === country);
    return availableLocally && (item.tier === 'A' || allowRestricted) && licenseAllows && withinRevenue && withinMau && inTerritory;
  }), [models, allowRestricted, allowNoncommercial, mockMode, aceStepMode, project]);
  const selectedModel = availableModels.find((item) => item.id === modelId) ?? availableModels[0];

  useEffect(() => {
    if (!modelId && availableModels.length) setModelId(availableModels[0].id);
    if (modelId && !availableModels.some((item) => item.id === modelId)) setModelId(availableModels[0]?.id ?? '');
  }, [availableModels, modelId]);

  useEffect(() => {
    void getPresets()
      .then(setPresets)
      .catch((cause: unknown) => setPresetError(cause instanceof Error ? cause.message : 'Could not load presets.'));
  }, []);

  const applyPresetParams = (params?: PresetParams) => {
    if (!params) return;
    if (typeof params.duration_s === 'number') setDuration(Math.max(10, Math.min(600, params.duration_s)));
    if ('bpm' in params) setBpm(params.bpm == null ? '' : String(params.bpm));
    if ('key' in params) setKey(params.key ?? '');
    if ('seed' in params) setSeed(params.seed == null ? '' : String(params.seed));
    if (typeof params.variants === 'number') setVariants(Math.max(1, Math.min(maxVariants, params.variants)));
    if (typeof params.thinking === 'boolean') setThinking(params.thinking);
  };

  const applyPreset = (preset: Preset) => {
    setPersonaWarning('');
    setAppliedPreset(undefined);
    setReferenceAssetId(null);
    if (preset.kind === 'lyrics') {
      const data = preset.data as { lyrics?: unknown };
      if (typeof data.lyrics !== 'string') {
        setPersonaWarning('This lyrics template has no lyrics to apply.');
        return;
      }
      setMode('custom');
      setLyrics(data.lyrics.slice(0, 4096));
      setAppliedPreset({ name: preset.name, kind: 'lyrics' });
      return;
    }
    if (preset.kind === 'style') {
      const data = preset.data as unknown as StylePresetData;
      if (typeof data.prompt !== 'string') {
        setPersonaWarning('This style preset has no prompt to apply.');
        return;
      }
      setPrompt(data.prompt.slice(0, 512));
      applyPresetParams(data.params);
      setAppliedPreset({ name: preset.name, kind: 'style' });
      return;
    }
    const data = preset.data as unknown as PersonaPresetData;
    if (typeof data.model_id !== 'string' || typeof data.prompt !== 'string') {
      setPersonaWarning('This persona is missing its model or prompt.');
      return;
    }
    const target = availableModels.find((item) => item.id === data.model_id);
    if (!target) {
      const model = models.find((item) => item.id === data.model_id);
      if (!model) {
        if (models.length === 0) {
          setModelId(data.model_id);
          setPrompt(data.prompt.slice(0, 512));
          setSeed(data.seed != null ? String(data.seed) : data.params?.seed != null ? String(data.params.seed) : '');
          applyPresetParams(data.params);
          setReferenceAssetId(
            typeof data.reference_asset_id === 'string' ? data.reference_asset_id : null,
          );
          setAppliedPreset({
            name: preset.name,
            kind: 'persona',
            reference: Boolean(data.reference_asset_id),
          });
          return;
        }
        setPersonaWarning('This persona references a model that is not in the local registry.');
        return;
      }
      if (aceStepMode && !ACESTEP_MODEL_IDS.has(model.id)) {
        setPersonaWarning(
          `${model.name} is registry-only for this release — it is not available with the ACE-Step backend. Switch to mock mode for labeled preview audio, or use an ACE-Step persona.`,
        );
        return;
      }
      const reason = model.restriction || 'This model is restricted by its license.';
      setPersonaWarning(`Warning: ${reason} This persona needs restricted models enabled and commercial mode off in Settings before it can be applied.`);
      return;
    }
    setModelId(target.id);
    setPrompt(data.prompt.slice(0, 512));
    setSeed(data.seed != null ? String(data.seed) : data.params?.seed != null ? String(data.params.seed) : '');
    applyPresetParams(data.params);
    setReferenceAssetId(typeof data.reference_asset_id === 'string' ? data.reference_asset_id : null);
    setAppliedPreset({ name: preset.name, kind: 'persona', reference: Boolean(data.reference_asset_id) });
  };

  const presetParams = (): PresetParams => ({
    duration_s: duration,
    ...(bpm.trim() ? { bpm: Number(bpm) } : {}),
    ...(key.trim() ? { key: key.trim() } : {}),
    ...(seed.trim() ? { seed: Number(seed) } : {}),
    variants,
    thinking,
  });

  const openPresetSave = (kind: SavePresetKind) => {
    setPresetError('');
    setPresetSaveKind(kind);
    setPresetName(
      prompt.trim().split(/[.!?\n]/)[0].slice(0, 48).trim() ||
        (kind === 'persona' ? 'My persona' : kind === 'lyrics' ? 'My lyrics template' : 'My style'),
    );
  };

  const savePreset = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!presetSaveKind || !presetName.trim() || presetBusy) return;
    setPresetBusy(true);
    setPresetError('');
    try {
      let data: Record<string, unknown>;
      if (presetSaveKind === 'style') {
        if (!prompt.trim()) throw new Error('Add a style prompt before saving a preset.');
        data = { prompt: prompt.trim(), params: presetParams() };
      } else if (presetSaveKind === 'lyrics') {
        if (!lyrics.trim()) throw new Error('Add lyrics before saving a template.');
        data = { lyrics };
      } else {
        if (!prompt.trim()) throw new Error('Add a style prompt before saving a persona.');
        if (!selectedModel) throw new Error('Select a model before saving a persona.');
        data = {
          model_id: selectedModel.id,
          prompt: prompt.trim(),
          ...(seed.trim() ? { seed: Number(seed) } : {}),
          params: presetParams(),
        };
      }
      const created = await createPreset({ name: presetName.trim(), kind: presetSaveKind, data });
      setPresets((current) => [...current, created]);
      setAppliedPreset({ name: created.name, kind: created.kind });
      setPresetSaveKind(null);
      setPresetName('');
    } catch (cause) {
      setPresetError(cause instanceof Error ? cause.message : 'Could not save this preset.');
    } finally {
      setPresetBusy(false);
    }
  };

  useEffect(() => () => stopWatching.current?.(), []);

  const isActive = generation?.status === 'queued' || generation?.status === 'running';
  const canGenerate = Boolean(project && selectedModel && backendReady && prompt.trim() && !busy && !isActive);
  const customLyrics = mode === 'custom' ? lyrics.trim() : '';
  const requestIsInstrumental = instrumental || !customLyrics;
  const modeNote = mode === 'idea'
    ? 'Idea mode is instrumental; add lyrics in Custom for vocals.'
    : !instrumental && !lyrics.trim()
      ? 'No lyrics: this request will be instrumental. Add lyrics above for vocals.'
      : '';

  const checkBackend = async () => {
    setBackendAction('checking');
    setBackendActionError('');
    try {
      await refreshHealth();
    } catch (cause) {
      setBackendActionError(cause instanceof Error ? cause.message : 'Could not check the ACE-Step connection.');
    } finally {
      setBackendAction(null);
    }
  };

  const changeBackend = async (music: MusicBackend) => {
    setBackendAction(music);
    setBackendActionError('');
    try {
      await switchMusicBackend(music);
    } catch (cause) {
      setBackendActionError(cause instanceof Error ? cause.message : `Could not switch to ${music === 'mock' ? 'mock mode' : 'ACE-Step'}.`);
    } finally {
      setBackendAction(null);
    }
  };

  useEffect(() => {
    if (project && focusStarter) {
      promptInput.current?.focus();
      setFocusStarter(false);
    }
  }, [project, focusStarter]);

  const createStarter = async () => {
    if (!mockMode || project || starterBusy) return;
    setStarterBusy(true);
    setStarterError('');
    try {
      await addProject(STARTER_PROJECT);
      setMode('idea');
      setPrompt((current) => current || STARTER_PROMPT);
      setInstrumental(true);
      setDuration(10);
      setVariants(1);
      setFocusStarter(true);
    } catch (cause) {
      setStarterError(cause instanceof Error ? cause.message : 'Could not create the demo project. Try again.');
    } finally {
      setStarterBusy(false);
    }
  };

  const submit = async (event?: React.FormEvent) => {
    event?.preventDefault();
    if (!project) { openProjectDialog(); return; }
    if (aceStepUnavailable) {
      setError({ message: 'ACE-Step is selected, but its local service is unavailable.', details: health?.backends?.music_error ?? health?.backends?.music_url });
      return;
    }
    if (!selectedModel) {
      setError({ message: 'No eligible music model is available.', details: 'Open Models to review the available models and their licenses.' });
      return;
    }
    if (!canGenerate) return;
    setBusy(true);
    setError(undefined);
    setGeneration(undefined);
    try {
      const requestPrompt = prompt.trim();
      const response = await createSong({
        project_id: project.id,
        title: requestPrompt.split(/[.!?\n]/)[0].slice(0, 52).trim() || 'Untitled Song',
        prompt: requestPrompt,
        lyrics: requestIsInstrumental ? '[Instrumental]' : customLyrics,
        instrumental: requestIsInstrumental,
        model_id: selectedModel.id,
        ...(referenceAssetId ? { reference_asset_id: referenceAssetId } : {}),
        params: {
          duration_s: duration,
          ...(bpm ? { bpm: Number(bpm) } : {}),
          ...(key.trim() ? { key: key.trim() } : {}),
          ...(seed.trim() ? { seed: Number(seed) } : {}),
          variants,
          thinking,
        },
      });
      setSongId(response.song.id);
      setGeneration(response.generation);
    } catch (cause) {
      const value = cause instanceof Error ? cause : new Error('Could not start generation.');
      setError({ message: value.message, details: 'details' in value ? String(value.details ?? '') : undefined });
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    if (!generation?.id || !songId || generation.status === 'failed' || generation.status === 'cancelled' || generation.status === 'succeeded') return;
    stopWatching.current?.();
    stopWatching.current = watchGeneration(generation.id, (update) => {
      setGeneration((current) => current ? { ...current, ...update } : current);
    }, async (done) => {
      setGeneration((current) => current ? { ...current, ...done, status: 'succeeded', progress: 100 } : current);
      await getSong(songId).catch(() => undefined);
      navigate(`/songs/${songId}`, { state: { autoplay: true } });
    }, (message) => {
      setGeneration((current) => current ? { ...current, status: 'failed', error: message } : current);
      setError({ message });
    });
    return () => stopWatching.current?.();
  }, [generation?.id, generation?.status, songId, navigate]);

  const cancel = async () => {
    if (!generation?.id) return;
    setCancelBusy(true);
    try {
      await cancelGeneration(generation.id);
      stopWatching.current?.();
      setGeneration((current) => current ? { ...current, status: 'cancelled', stage: 'cancelled' } : current);
    } catch (cause) {
      setError({ message: cause instanceof Error ? cause.message : 'Could not cancel generation.' });
    } finally {
      setCancelBusy(false);
    }
  };

  const onKeys = (event: React.KeyboardEvent<HTMLFormElement>) => {
    if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') void submit(event);
  };

  return (
    <div className="studio-page">
      <PageHeading eyebrow="YOUR CREATIVE SPACE" title="Music studio" subtitle="Sketch an instrumental or add lyrics for a vocal track." />

      {aceStepUnavailable && <section className="backend-unavailable" role="alert" aria-labelledby="backend-unavailable-title">
        <span className="backend-unavailable-icon">!</span>
        <div className="backend-unavailable-copy">
          <strong id="backend-unavailable-title">ACE-Step is selected, but the local service is unavailable.</strong>
          <p>Start ACE-Step to generate real audio. OpenMusic keeps using this backend selection and will not switch to mock generation automatically.</p>
          <div className="backend-unavailable-details"><span>ACE-Step API</span><code>{health?.backends?.music_url ?? 'http://127.0.0.1:8001'}</code></div>
          {health?.backends?.music_error && <details><summary>Connection details</summary><pre>{health.backends.music_error}</pre></details>}
          <a href={ACESTEP_DOCS_URL} target="_blank" rel="noreferrer">ACE-Step setup and documentation <span>↗</span></a>
          <div className="backend-actions">
            <button className="button secondary" type="button" onClick={() => void checkBackend()} disabled={backendAction !== null}>
              {backendAction === 'checking' ? 'Checking…' : 'Check again'}
            </button>
            <button className="button primary" type="button" onClick={() => void changeBackend('mock')} disabled={backendAction !== null}>
              {backendAction === 'mock' ? 'Switching…' : 'Use mock mode'}
            </button>
          </div>
          {backendActionError && <p className="backend-action-error" role="alert">{backendActionError}</p>}
        </div>
      </section>}

      {mockMode && <section className="backend-mock" aria-labelledby="backend-mock-title">
        <div className="backend-mock-copy">
          <strong id="backend-mock-title">Mock mode is selected.</strong>
          <p>Mock mode makes synthetic WAVs for checking the workflow, not AI-generated music. Connect ACE-Step for local model generation.</p>
          {backendActionError && <p className="backend-action-error" role="alert">{backendActionError}</p>}
        </div>
        <button className="button secondary" type="button" onClick={() => void changeBackend('acestep')} disabled={backendAction !== null}>
          {backendAction === 'acestep' ? 'Connecting…' : 'Connect ACE-Step'}
        </button>
      </section>}

      {!project ? (
        <section className="first-project-card">
          <div className="first-project-art"><span>♫</span><i /><i /><i /></div>
          <div>
            <p className="eyebrow">WELCOME TO OPENMUSIC</p>
            <h2>Start with a project</h2>
            <p>Create a space for your songs, prompts and versions.</p>
            <div className="first-project-actions">
              <button className="button primary" type="button" onClick={openProjectDialog} disabled={starterBusy}>Create project <span>↗</span></button>
              {showStarter && (
                <button className="button secondary" type="button" onClick={() => void createStarter()} disabled={starterBusy}>
                  {starterBusy ? 'Creating demo project…' : 'Create demo project'}
                </button>
              )}
            </div>
            {showStarter && (
              <p>The demo loads an editable prompt for one 10-second take. Nothing runs until you choose Generate song.</p>
            )}
            {starterError && <p className="inline-error" role="alert">{starterError}</p>}
          </div>
        </section>
      ) : null}

      <form className="studio-card" onSubmit={(event) => void submit(event)} onKeyDown={onKeys}>
        <div className="studio-card-head">
          <div><span className="section-index">01</span><div><p className="eyebrow">START WITH AN IDEA</p><h2>What should it sound like?</h2></div></div>
          <div className="mode-switch" role="tablist" aria-label="Creation mode">
            <button type="button" role="tab" aria-selected={mode === 'idea'} className={mode === 'idea' ? 'selected' : ''} onClick={() => setMode('idea')}>✦ Idea</button>
            <button type="button" role="tab" aria-selected={mode === 'custom'} className={mode === 'custom' ? 'selected' : ''} onClick={() => setMode('custom')}>☷ Custom</button>
          </div>
        </div>
        <section className="preset-bar" aria-label="Presets and personas">
          <div className="preset-picker">
            <span className="preset-icon">✦</span>
            <label className="field-label" htmlFor="preset-picker">Presets &amp; personas</label>
            <select
              id="preset-picker"
              aria-label="Load preset"
              value=""
              onChange={(event) => {
                const preset = presets.find((item) => item.id === event.target.value);
                if (preset) applyPreset(preset);
              }}
            >
              <option value="">Load a preset…</option>
              {presets.some((item) => item.kind === 'style') && <optgroup label="Style presets">
                {presets.filter((item) => item.kind === 'style').map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
              </optgroup>}
              {presets.some((item) => item.kind === 'lyrics') && <optgroup label="Lyrics templates">
                {presets.filter((item) => item.kind === 'lyrics').map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
              </optgroup>}
              {presets.some((item) => item.kind === 'persona') && <optgroup label="Personas">
                {presets.filter((item) => item.kind === 'persona').map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
              </optgroup>}
            </select>
            {appliedPreset && <span className="applied-preset" role="status">
              <strong>{appliedPreset.kind === 'persona' ? 'Persona' : appliedPreset.kind === 'lyrics' ? 'Lyrics' : 'Style'} · {appliedPreset.name}</strong>
              {appliedPreset.reference && referenceAssetId && (
                <span className="persona-reference-badge">
                  Reference audio
                  <button type="button" className="icon-button" aria-label="Clear reference audio" onClick={() => { setReferenceAssetId(null); setAppliedPreset((current) => current ? { ...current, reference: false } : current); }}>×</button>
                </span>
              )}
            </span>}
          </div>
          <div className="preset-actions">
            <button type="button" className="preset-save" onClick={() => openPresetSave('style')} disabled={!prompt.trim()}>Save as style preset</button>
            {mode === 'custom' && <button type="button" className="preset-save" onClick={() => openPresetSave('lyrics')} disabled={!lyrics.trim()}>Save as lyrics template</button>}
            <button type="button" className="preset-save" onClick={() => openPresetSave('persona')} disabled={!prompt.trim() || !selectedModel}>Save as persona</button>
          </div>
          {personaWarning && <p className="snapshot-warning preset-warning" role="status">{personaWarning}</p>}
          {presetError && !presetSaveKind && <p className="inline-error preset-inline-error" role="alert">{presetError}</p>}
        </section>
        {mode === 'custom' && <label className="field-label" htmlFor="song-prompt">Style direction</label>}
        <div className="prompt-wrap">
          <textarea
            id="song-prompt"
            ref={promptInput}
            value={prompt}
            onChange={(event) => setPrompt(event.target.value.slice(0, 512))}
            placeholder="Describe your song — style, mood, subject, instruments."
            maxLength={512}
            rows={mode === 'idea' ? 4 : 3}
            aria-label={mode === 'idea' ? 'Describe your song' : 'Style direction'}
          />
          <div className="prompt-decoration"><span>✳</span><span>✦</span><span>∿</span></div>
          <div className="textarea-foot"><span>Be as specific or as unexpected as you like</span><span className="mono">{prompt.length} / 512</span></div>
        </div>
        {mode === 'custom' && (
          <div className="custom-lyrics">
            <div className="field-row"><label className="field-label" htmlFor="lyrics">Lyrics <span className="optional-label">Optional</span></label><span className="mono muted">{lyrics.length} / 4096</span></div>
            <textarea id="lyrics" value={lyrics} onChange={(event) => setLyrics(event.target.value.slice(0, 4096))} placeholder="Leave blank for instrumental." rows={5} maxLength={4096} disabled={instrumental} />
          </div>
        )}
        <div className="studio-options">
          <label className="toggle-label"><input type="checkbox" checked={instrumental} onChange={(event) => setInstrumental(event.target.checked)} /><span className="toggle-track"><i /></span><span><strong>Instrumental</strong><small>No vocals, just music</small></span></label>
          <div className="selected-model"><span className="model-orbit">◌</span><span className="model-copy"><small>MODEL</small><strong>{selectedModel?.name ?? 'No eligible model'}</strong>{mockMode && selectedModel && <em>Mock audio · model weights not loaded</em>}{aceStepMode && selectedModel && <em>ACE-Step backend · real audio</em>}</span>{selectedModel && <LicenseBadge license={selectedModel.license.weights_license} />}
            {availableModels.length > 1 ? <select aria-label="Music model" value={selectedModel?.id ?? ''} onChange={(event) => setModelId(event.target.value)}>{availableModels.map((item) => <option key={item.id} value={item.id}>{item.name} · {item.license.weights_license}</option>)}</select> : null}
          </div>
        </div>
        {selectedModel?.license_snapshot_incomplete && <p className="snapshot-warning" role="status">License snapshot incomplete</p>}
        {selectedModel && !selectedModel.license.commercial_ok && <p className="snapshot-warning" role="status">Warning: {selectedModel.restriction || 'Non-commercial use only. Review the license before use.'}</p>}
        <div className="advanced-wrap">
          <button type="button" className="advanced-toggle" aria-expanded={advanced} onClick={() => setAdvanced((current) => !current)}><span className={`chevron ${advanced ? 'open' : ''}`}>›</span><span>Advanced settings</span><small>Duration, tempo, key, seed</small></button>
          {advanced && (
            <div className="advanced-panel">
              <div className="duration-control"><div className="field-row"><label className="field-label" htmlFor="duration">Duration</label><span className="mono duration-number">{duration} sec</span></div><input id="duration" type="range" min="10" max="600" step="5" value={duration} onChange={(event) => setDuration(Number(event.target.value))} /><div className="range-hints"><span>0:10</span><span>10:00</span></div></div>
              <label className="form-control"><span>BPM <small>Optional</small></span><input aria-label="BPM" type="number" min="30" max="300" value={bpm} onChange={(event) => setBpm(event.target.value)} placeholder="Auto" /></label>
              <label className="form-control"><span>Key <small>Optional</small></span><input aria-label="Key" value={key} onChange={(event) => setKey(event.target.value)} placeholder="Auto" /></label>
              <label className="form-control"><span>Seed <small>Optional</small></span><input aria-label="Seed" type="number" min="0" value={seed} onChange={(event) => setSeed(event.target.value)} placeholder="Random" /></label>
              <div className="form-control variant-control">
                <span>Variants <small>1–{maxVariants} takes per run</small></span>
                <div className="stepper">
                  <button type="button" aria-label="Decrease variants" onClick={() => setVariants((current) => Math.max(1, current - 1))} disabled={variants <= 1}>−</button>
                  <strong>{variants}</strong>
                  <button type="button" aria-label="Increase variants" onClick={() => setVariants((current) => Math.min(maxVariants, current + 1))} disabled={variants >= maxVariants}>＋</button>
                </div>
              </div>
              <label className="toggle-label thinking-toggle"><input type="checkbox" checked={thinking} onChange={(event) => setThinking(event.target.checked)} disabled={mockMode} /><span className="toggle-track"><i /></span><span><strong>Thinking</strong><small>Unavailable in mock mode</small></span></label>
            </div>
          )}
        </div>
        {error && <ErrorNotice message={error.message} details={error.details} onDismiss={() => setError(undefined)} />}
        {!availableModels.length && models.length > 0 && <div className="restricted-callout"><strong>No eligible model is ready.</strong><span>Review restricted models in Settings or install a Tier A model.</span></div>}
        <div className="generate-row">
          {modeNote && <p className="studio-mode-note" role="note">{modeNote}</p>}
          <div className="generate-hint"><span className="shortcut-pill">⌃ ↵</span><span>to generate</span></div>
          <button className="button generate-button" type="submit" disabled={!canGenerate}>{busy ? <><span className="button-spinner" /> Starting…</> : <>Generate song <span className="generate-arrow">↗</span></>}</button>
        </div>
      </form>

      {presetSaveKind && (
        <div className="modal-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setPresetSaveKind(null); }}>
          <form className="modal-card" role="dialog" aria-modal="true" aria-labelledby="preset-dialog-title" onSubmit={(event) => void savePreset(event)}>
            <div className="modal-icon">✦</div>
            <button type="button" className="modal-close icon-button" aria-label="Close preset dialog" onClick={() => setPresetSaveKind(null)}>×</button>
            <p className="eyebrow">KEEP THIS SOUND</p>
            <h2 id="preset-dialog-title">{presetSaveKind === 'persona' ? 'Save as persona' : presetSaveKind === 'lyrics' ? 'Save as lyrics template' : 'Save as style preset'}</h2>
            <p className="modal-copy">
              {presetSaveKind === 'persona'
                ? 'Personas reuse a model, seed, prompt, and generation settings. License gating is applied when the persona is used.'
                : presetSaveKind === 'lyrics'
                  ? 'Lyrics templates apply their words to a new song in Custom mode.'
                  : 'Style presets reuse your prompt and generation settings on a new song.'}
            </p>
            <label className="field-label" htmlFor="preset-name">Preset name</label>
            <input id="preset-name" aria-label="Preset name" autoFocus maxLength={200} value={presetName} onChange={(event) => setPresetName(event.target.value)} placeholder="e.g. Dreamy synthwave" />
            {presetError && <div className="inline-error" role="alert">{presetError}</div>}
            <div className="modal-actions">
              <button type="button" className="button secondary" onClick={() => setPresetSaveKind(null)} disabled={presetBusy}>Cancel</button>
              <button className="button primary" disabled={presetBusy || !presetName.trim()}>{presetBusy ? 'Saving…' : 'Save preset'}</button>
            </div>
          </form>
        </div>
      )}

      {generation && <GenerationNotice status={generation.status} stage={generation.stage} progress={generation.progress} backend={health?.backends?.music} busy={cancelBusy} onCancel={() => void cancel()} />}

      <div className="studio-lower">
        <section className="quick-note"><div className="note-icon">✦</div><div><strong>Your music stays yours.</strong><p>Generated songs are saved locally in your Library. No account or cloud upload required.</p></div><span className="note-spark">∿</span></section>
        <section className="recent-section"><div className="section-heading"><div><p className="eyebrow">KEEP THE MOMENTUM</p><h2>Explore your workspace</h2></div><span className="home-arrow">→</span></div><div className="workspace-links"><a href="/library"><span className="workspace-icon library-icon">▤</span><span><strong>Your Library</strong><small>Pick up where you left off</small></span><b>→</b></a><a href="/models"><span className="workspace-icon model-icon">◈</span><span><strong>Model library</strong><small>See licenses and availability</small></span><b>→</b></a></div></section>
      </div>
    </div>
  );
}
