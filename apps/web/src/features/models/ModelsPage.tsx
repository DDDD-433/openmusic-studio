import { useState } from 'react';
import { acceptModelLicense } from '../../lib/api';
import { EmptyState, LicenseBadge, PageHeading, useApp } from '../../app/App';

export function ModelsPage() {
  const { models } = useApp();
  const [showRestricted, setShowRestricted] = useState(false);
  const tierA = models.filter((model) => model.tier === 'A');
  const tierB = models.filter((model) => model.tier !== 'A');
  return (
    <div className="models-page">
      <PageHeading eyebrow="BUILT FOR LOCAL CREATION" title="Model library" subtitle="Know what powers your sound. Every model has a visible license." actions={<span className="model-count"><span className="status-dot online" />{models.filter((item) => item.installed).length} READY</span>} />
      <div className="models-callout"><span className="callout-icon">◈</span><div><strong>Mock generation runs on your machine</strong><p>OpenMusic does not send prompts or audio to a cloud service.</p></div><span className="callout-shield">⌑</span></div>
      {!models.length ? <EmptyState icon="◈" title="No model information yet" message="Connect the local API to review the installed models and their license terms." /> : (
        <>
          <div className="section-heading model-section-head"><div><p className="eyebrow">DEFAULT MODELS</p><h2>Commercial friendly <span className="subtle-count">{tierA.length}</span></h2><p className="section-description">Tier A registry entries; verified snapshots require explicit acceptance before generation.</p></div><span className="section-label">TIER A · OPEN LICENSES</span></div>
          <div className="model-grid">{tierA.map((model) => <ModelCard key={model.id} model={model} />)}</div>
          <section className="restricted-section">
            <button className="restricted-header" aria-expanded={showRestricted} onClick={() => setShowRestricted((current) => !current)}><span className={`chevron ${showRestricted ? 'open' : ''}`}>›</span><div><strong>Restricted models</strong><small>Review terms before enabling</small></div><span className="tier-b-pill">TIER B · RESTRICTED</span><span className="restricted-count">{tierB.length} models</span></button>
            {showRestricted && <><div className="restricted-warning"><span>!</span><p>These models have additional commercial or research restrictions. Read the license before using generated audio in a project.</p></div><div className="model-grid">{tierB.map((model) => <ModelCard key={model.id} model={model} />)}</div></>}
          </section>
          <div className="models-footnote"><span>ⓘ</span><p>License details are informational. Review each model’s original license before distributing generated audio.</p></div>
        </>
      )}
    </div>
  );
}

function ModelCard({ model }: { model: ReturnType<typeof useApp>['models'][number] }) {
  const safeLicenseId = encodeURIComponent(model.id);
  const { project, refreshModels } = useApp();
  const [accepting, setAccepting] = useState(false);
  const [acceptError, setAcceptError] = useState('');
  const [confirmOpen, setConfirmOpen] = useState(false);
  const commercialBlocked = !model.license.commercial_ok && project?.settings?.commercial_mode !== false;
  const needsAcceptance = !model.license_snapshot_incomplete && !model.license_accepted;
  const restrictions = [];
  if (!model.license.commercial_ok) restrictions.push('Non-commercial use');
  if (model.license.revenue_cap_usd) restrictions.push(`Revenue cap $${model.license.revenue_cap_usd.toLocaleString()}`);
  if (model.license.mau_cap) restrictions.push(`${model.license.mau_cap.toLocaleString()} MAU cap`);
  if (model.license.territory_exclusions?.length) restrictions.push(`${model.license.territory_exclusions.length} territory exclusions`);

  const acceptLicense = async () => {
    if (!model.license_snapshot_hash || !project?.id) return;
    setAccepting(true);
    setAcceptError('');
    try {
      await acceptModelLicense(model.id, model.license_snapshot_hash, project.id);
      setConfirmOpen(false);
      await refreshModels();
    } catch (error) {
      setAcceptError(error instanceof Error ? error.message : 'Could not record license acceptance.');
    } finally {
      setAccepting(false);
    }
  };

  return (
    <article className={`model-card ${model.tier === 'A' ? '' : 'restricted-model-card'}`}>
      <div className="model-card-top"><span className={`model-card-icon ${model.tier === 'A' ? 'model-a' : 'model-b'}`}>◈</span><div className="model-card-status"><span className={`status-dot ${model.installed ? 'online' : 'neutral'}`} /><span>{model.installed ? 'Installed' : 'Not installed'}</span></div></div>
      <h3>{model.name}</h3><p className="model-task">{model.task ? modelTaskLabel(model.task) : 'Music generation'}{model.size_gb ? ` · ${model.size_gb} GB` : ''}</p>
      {model.license_snapshot_incomplete && <p className="snapshot-warning" role="status">License snapshot incomplete</p>}
      {!model.license_snapshot_incomplete && model.license_accepted && <p className="model-note" role="status">License snapshot accepted for this archive hash.</p>}
      {needsAcceptance && <p className="snapshot-warning" role="status">Read and accept the archived license before generating with this model.</p>}
      <div className="model-license-row"><LicenseBadge license={model.license.weights_license} tier={model.tier} /><span className={model.license.commercial_ok ? 'commercial-ok' : 'commercial-limited'}>{model.license.commercial_ok ? 'Commercial OK' : 'Restricted'}</span></div>
      {commercialBlocked && <p className="snapshot-warning">Blocked in commercial mode</p>}
      {model.restriction && <p className="model-restrictions">{model.restriction}</p>}
      {restrictions.length > 0 ? <p className="model-restrictions">{restrictions.join(' · ')}</p> : <p className="model-note">{model.notes || (model.license.attribution_required ? 'Attribution required on distribution.' : 'No additional restrictions listed.')}</p>}
      <div className="model-card-actions">
        <a href={`/api/licenses/${safeLicenseId}`} target="_blank" rel="noreferrer">View license <span>↗</span></a>
        {needsAcceptance && (
          <button type="button" className="text-button" disabled={accepting} onClick={() => setConfirmOpen(true)}>
            {accepting ? 'Accepting…' : 'Accept license'}
          </button>
        )}
        <span className="model-source-muted">Local registry</span>
      </div>
      {confirmOpen && (
        <AcceptDialog modelId={model.id} modelName={model.name} accepting={accepting} onAccept={() => void acceptLicense()} onCancel={() => setConfirmOpen(false)} />
      )}
      {acceptError && <p className="snapshot-warning">{acceptError}</p>}
    </article>
  );
}

function modelTaskLabel(task: string): string {
  if (task === 'separation') return 'Separation · external tool';
  if (task === 'music') return 'Music generation';
  return task.replaceAll('_', ' ');
}

function AcceptDialog({
  modelId,
  modelName,
  accepting,
  onAccept,
  onCancel,
}: {
  modelId: string;
  modelName: string;
  accepting: boolean;
  onAccept: () => void;
  onCancel: () => void;
}) {
  return (
    <div className="model-accept-dialog" role="dialog" aria-labelledby={`accept-${modelId}`}>
      <p id={`accept-${modelId}`}><strong>Confirm license acceptance</strong></p>
      <p className="model-note">You must read the archived license text and confirm you accept its terms for the current snapshot hash before generating with {modelName}.</p>
      <div className="model-card-actions">
        <button type="button" className="text-button" disabled={accepting} onClick={onAccept}>I have read and accept</button>
        <button type="button" className="text-button" onClick={onCancel}>Cancel</button>
      </div>
    </div>
  );
}