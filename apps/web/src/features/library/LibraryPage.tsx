import { useEffect, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { deleteSong, generationAsset, getSong, getSongs, patchGeneration } from '../../lib/api';
import type { Generation, Song, SongQuery } from '../../lib/types';
import { EmptyState, ErrorNotice, LicenseBadge, PageHeading, useApp } from '../../app/App';

type SongWithExtra = Song & { duration_s?: number; favorite?: boolean };

export function LibraryPage() {
  const { project, projectId, projects, setProjectId, models, chooseTrack } = useApp();
  const [songs, setSongs] = useState<SongWithExtra[]>([]);
  const [favoriteIds, setFavoriteIds] = useState<string[]>([]);
  const [projectTotal, setProjectTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [query, setQuery] = useState('');
  const [voiceFilter, setVoiceFilter] = useState('all');
  const [modelFilter, setModelFilter] = useState('all');
  const [favoritesOnly, setFavoritesOnly] = useState(false);
  const [sinceDate, setSinceDate] = useState('');
  const [untilDate, setUntilDate] = useState('');
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState('');
  const [busyId, setBusyId] = useState('');
  const [favoriteBusyId, setFavoriteBusyId] = useState('');
  const navigate = useNavigate();

  useEffect(() => {
    if (!projectId) { setProjectTotal(0); return; }
    let active = true;
    void getSongs(projectId)
      .then((items) => { if (active) setProjectTotal(items.length); })
      .catch(() => { if (active) setProjectTotal(0); });
    return () => { active = false; };
  }, [projectId, revision]);

  useEffect(() => {
    if (!projectId) { setSongs([]); setFavoriteIds([]); return; }
    let active = true;
    setLoading(true);
    setError('');
    const filters: SongQuery = {};
    if (modelFilter !== 'all') filters.model = modelFilter;
    if (voiceFilter !== 'all') filters.instrumental = voiceFilter === 'instrumental';
    if (favoritesOnly) filters.favorite = true;
    if (query.trim()) filters.q = query.trim();
    if (sinceDate) filters.since = sinceDate;
    if (untilDate) filters.until = untilDate;
    const timer = window.setTimeout(() => {
      void Promise.all([getSongs(projectId, filters), getSongs(projectId, { favorite: true })])
        .then(([items, favorites]) => {
          if (!active) return;
          setSongs(items);
          setFavoriteIds(favorites.map((song) => song.id));
        })
        .catch((cause: unknown) => { if (active) setError(cause instanceof Error ? cause.message : 'Could not load songs.'); })
        .finally(() => { if (active) setLoading(false); });
    }, query.trim() ? 220 : 0);
    return () => { active = false; window.clearTimeout(timer); };
  }, [projectId, modelFilter, voiceFilter, favoritesOnly, query, sinceDate, untilDate, revision]);

  const toggleFavorite = async (song: SongWithExtra) => {
    if (favoriteBusyId) return;
    setFavoriteBusyId(song.id);
    setError('');
    try {
      const detail = await getSong(song.id);
      const favorited = detail.versions.filter((version) => version.favorite);
      if (favorited.length) {
        await Promise.all(favorited.map((version) => patchGeneration(version.id, { favorite: false })));
      } else {
        const latest = [...detail.versions].reverse().find((version) => version.status === 'succeeded') ?? detail.versions.at(-1);
        if (!latest) throw new Error('This song has no version to favorite yet.');
        await patchGeneration(latest.id, { favorite: true });
      }
      setRevision((current) => current + 1);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not update this favorite.');
    } finally {
      setFavoriteBusyId('');
    }
  };

  const playSong = async (song: SongWithExtra) => {
    setBusyId(song.id);
    setError('');
    try {
      const detail = await getSong(song.id);
      const latest = [...detail.versions].reverse().find((generation) => generation.status === 'succeeded') ?? detail.versions[0];
      const asset = latest ? generationAsset(latest, detail.assets) : detail.assets.find((item) => item.kind === 'audio');
      if (!asset) throw new Error('This song has no playable audio yet.');
      chooseTrack({ asset: { ...asset, duration_s: asset.duration_s ?? latest?.duration_s }, title: detail.song.title, version: latest?.version }, true);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not play this song.');
    } finally {
      setBusyId('');
    }
  };

  const removeSong = async (song: SongWithExtra) => {
    if (!window.confirm(`Delete “${song.title}” and its generated versions? This can’t be undone.`)) return;
    try {
      await deleteSong(song.id);
      setSongs((current) => current.filter((item) => item.id !== song.id));
      setProjectTotal((current) => Math.max(0, current - 1));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not delete song.');
    }
  };

  return (
    <div className="library-page">
      <PageHeading eyebrow="YOUR WORK, KEPT CLOSE" title="Library" subtitle={project ? `Songs in ${project.name}` : 'Choose a project to see your songs.'} actions={<span className="library-count"><strong>{songs.length.toString().padStart(2, '0')}</strong> TRACKS</span>} />
      {error && <ErrorNotice message={error} onDismiss={() => setError('')} />}
      <div className="library-toolbar">
        <label className="search-control"><span>⌕</span><input aria-label="Search songs" value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Search your songs…" /><kbd>⌘ K</kbd></label>
        <div className="filter-group library-controls">
          <label className="select-filter"><span>Project</span><select aria-label="Filter by project" value={projectId} onChange={(event) => setProjectId(event.target.value)}>{!projects.length && <option value="">No project</option>}{projects.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
          <label className="date-filter"><span>Since</span><input type="date" aria-label="Since date" value={sinceDate} onChange={(event) => setSinceDate(event.target.value)} /></label>
          <label className="date-filter"><span>Until</span><input type="date" aria-label="Until date" value={untilDate} onChange={(event) => setUntilDate(event.target.value)} /></label>
          <label className="select-filter"><span>Model</span><select aria-label="Filter by model" value={modelFilter} onChange={(event) => setModelFilter(event.target.value)}><option value="all">All models</option>{models.filter((item) => item.task !== 'separation').map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
          <label className="select-filter"><span>Type</span><select aria-label="Filter by type" value={voiceFilter} onChange={(event) => setVoiceFilter(event.target.value)}><option value="all">All tracks</option><option value="vocal">Vocals</option><option value="instrumental">Instrumentals</option></select></label>
          <button className={`filter-button ${favoritesOnly ? 'active' : ''}`} aria-pressed={favoritesOnly} onClick={() => setFavoritesOnly((current) => !current)}>♡ <span>Favorites</span></button>
        </div>
      </div>
      <div className="library-results-bar"><span>{loading ? 'Loading your tracks…' : `${songs.length} ${songs.length === 1 ? 'track' : 'tracks'}`}</span><button className="sort-control">Recently added <span>⌄</span></button></div>
      {!projectId ? <EmptyState icon="▤" title="Select a project" message="Choose a project from the top bar to browse its songs." />
        : loading ? <div className="skeleton-grid" aria-label="Loading songs"><div /><div /><div /></div>
          : songs.length === 0 ? <EmptyState icon="♫" title={projectTotal ? 'No matches yet' : 'Your library is a blank canvas'} message={projectTotal ? 'Try a different search or filter.' : 'Your generated songs will appear here.'} action={!projectTotal ? <Link className="button secondary" to="/">Make your first song <span>↗</span></Link> : undefined} />
            : <div className="song-grid">{songs.map((song, index) => <SongCard key={song.id} song={song} index={index} favorite={favoriteIds.includes(song.id)} favoriteBusy={favoriteBusyId === song.id} busy={busyId === song.id} modelName={models.find((item) => item.id === (song.model_id ?? latestGeneration(song)?.model_id))?.name} license={models.find((item) => item.id === (song.model_id ?? latestGeneration(song)?.model_id))?.license.weights_license} onFavorite={() => void toggleFavorite(song)} onPlay={() => void playSong(song)} onOpen={() => navigate(`/songs/${song.id}`)} onDelete={() => void removeSong(song)} />)}</div>}
      <footer className="library-footer"><span>LOCAL COLLECTION</span><span>Everything stays on your device</span><span>{projectTotal.toString().padStart(2, '0')} songs</span></footer>
    </div>
  );
}

function SongCard({ song, index, favorite, favoriteBusy, busy, modelName, license, onFavorite, onPlay, onOpen, onDelete }: { song: SongWithExtra; index: number; favorite: boolean; favoriteBusy: boolean; busy: boolean; modelName?: string; license?: string; onFavorite: () => void; onPlay: () => void; onOpen: () => void; onDelete: () => void }) {
  const palette = ['cover-lilac', 'cover-amber', 'cover-blue', 'cover-rose', 'cover-green'];
  const generation = latestGeneration(song);
  const duration = song.duration_s ?? generation?.duration_s;
  return (
    <article className="song-card">
      <div className={`song-cover ${palette[index % palette.length]}`} onClick={onOpen} role="button" tabIndex={0} onKeyDown={(event) => { if (event.key === 'Enter') onOpen(); }} aria-label={`Open ${song.title}`}>
        <div className="cover-art-grid"><i /><i /><i /><i /><i /><i /><i /><i /><i /></div><div className="cover-motif">{['◉', '◒', '✳', '∿', '◌'][index % 5]}</div><span className="cover-caption">OPENMUSIC · {String(index + 1).padStart(2, '0')}</span>
        <button className="card-play-button" onClick={(event) => { event.stopPropagation(); onPlay(); }} aria-label={`Play ${song.title}`} disabled={busy}>{busy ? '…' : '▶'}</button>
      </div>
      <div className="song-card-body"><div className="song-card-heading"><div><h2 title={song.title}>{song.title}</h2><p>{song.instrumental ? 'Instrumental' : 'Song'} <span>·</span> {duration ? `${Math.floor(duration / 60)}:${String(Math.floor(duration % 60)).padStart(2, '0')}` : 'Duration pending'}</p></div><button className={`favorite-button ${favorite ? 'favorited' : ''}`} aria-label={favorite ? `Remove ${song.title} from favorites` : `Add ${song.title} to favorites`} onClick={onFavorite} disabled={favoriteBusy}>{favorite ? '♥' : '♡'}</button></div>
        <div className="song-card-meta"><span className="model-name"><span className="tiny-orbit">◌</span>{modelName ?? generation?.model_id ?? 'Music model'}</span>{license && <LicenseBadge license={license} />}</div>
        <div className="song-card-bottom"><span>{song.created_at ? new Date(song.created_at).toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) : 'Just now'}</span><div><button className="text-button" onClick={onOpen}>Open song <span>↗</span></button><button className="more-button" title="Delete song" aria-label={`Delete ${song.title}`} onClick={onDelete}>···</button></div></div>
      </div>
    </article>
  );
}

function latestGeneration(song: Song): Generation | undefined {
  const versions = song.versions ?? song.generations ?? [];
  return [...versions].sort((a, b) => b.version - a.version)[0];
}
