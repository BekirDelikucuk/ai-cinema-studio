import {useEffect, useState} from 'react';
import {createRoot} from 'react-dom/client';
import './style.css';

type Scalar = string | number;
type Body = Record<string, Scalar>;
type Row = {id: string; kind: string; parent: string; revision: number; body: Body};
type Job = {id: string; action: string; state: string; cursor: number; targets: string; error: string; label?: string};
type Status = {comfy?: {online: boolean}; ollama?: {online: boolean; models?: string[]}; voices?: string[]; lipSync?: string};
type Field = [string, string, ('area' | 'number' | 'image' | 'audio' | 'video' | 'character' | 'location' | 'voice' | 'model' | 'quality' | 'wan_mode' | 'wan_frames' | 'episode_role')?];

const sections = [
  ['Dashboard', '◈'], ['Series Manager', '▤'], ['Character Studio', '♙'], ['Location Studio', '⌖'],
  ['Seasons & Episodes', '▥'], ['Script Studio', '≡'], ['Storyboard Editor', '▦'],
  ['Video Generation', '▷'], ['Voice & Lip Sync', '◌'], ['Audio Studio', '♫'],
  ['Timeline Editor', '≋'], ['Production Queue', '☷'], ['Export Studio', '↗'], ['Settings', '⚙'],
];
const seriesFields: Field[] = [
  ['title', 'Series title'], ['genre', 'Genre'], ['prompt', 'Story prompt', 'area'], ['style', 'Visual style'],
  ['seasons', 'Target seasons', 'number'], ['episodes', 'Episodes per season', 'number'],
  ['duration', 'Target episode seconds', 'number'], ['language', 'Dialogue language'],
  ['instructions', 'Creative instructions', 'area'], ['width', 'Width', 'number'], ['height', 'Height', 'number'],
  ['fps', 'Frame rate', 'number'], ['quality', 'Default engine / quality (empty = AnimateDiff Cinema)', 'quality'], ['bible', 'Series bible', 'area'], ['canon', 'Canonical events and objects', 'area'],
  ['mysteries', 'Unresolved mysteries', 'area'], ['states', 'Current character states', 'area'],
  ['world_rules', 'World rules', 'area'], ['story_boundaries', 'Story boundaries', 'area'],
  ['world_as_of', 'World state as of (episode / scene)', 'area'],
  ['story_time', 'Story time', 'area'],
  ['time_of_day', 'Time of day', 'area'],
  ['world_environment', 'World environment', 'area'],
  ['world_events', 'Active events and anomalies', 'area'],
  ['world_objects', 'Important objects and equipment', 'area'],
  ['world_constraints', 'Current constraints and unresolved conditions', 'area'],

];
const characterFields: Field[] = [
  ['title', 'Name'], ['age', 'Age'], ['appearance', 'Face and appearance', 'area'], ['body', 'Body characteristics', 'area'],
  ['personality', 'Personality', 'area'], ['wardrobe', 'Wardrobe variations', 'area'],
  ['voice', 'Voice profile', 'voice'], ['background', 'Background story', 'area'],
  ['relationships', 'Relationships', 'area'], ['development', 'Character development', 'area'],
  ['motivations', 'Motivations', 'area'],
  ['long_term_goals', 'Long-term goals', 'area'],
  ['current_objectives', 'Current objectives', 'area'],
  ['known_facts', 'Known facts', 'area'],
  ['unknown_facts', 'Unknown facts', 'area'],
  ['secrets', 'Secrets', 'area'],
  ['emotional_state', 'Emotional state', 'area'],
  ['physical_state', 'Physical state', 'area'],
  ['behavioral_rules', 'Behavioral rules', 'area'],
  ['memory_as_of', 'Memory as of (episode / scene)', 'area'],
  ['prompt', 'Generation prompt', 'area'], ['reference', 'Selected face reference', 'image'],
];
const locationFields: Field[] = [['title', 'Name'], ['description', 'Description', 'area'],
  ['location_history', 'Location history', 'area'],
  ['geographic_context', 'Geographic context', 'area'],
  ['permanent_layout', 'Permanent layout', 'area'],
  ['connected_areas', 'Connected areas', 'area'],
  ['permanent_objects', 'Permanent objects', 'area'],
  ['current_condition', 'Current condition', 'area'],
  ['environmental_state', 'Environmental state', 'area'],
  ['lighting_continuity', 'Lighting continuity', 'area'],
  ['access_restrictions', 'Access restrictions', 'area'],
  ['established_events', 'Established events', 'area'],
  ['continuity_rules', 'Continuity rules', 'area'],
  ['memory_as_of', 'Memory as of (episode / scene)', 'area'],
  ['prompt', 'Generation prompt', 'area'], ['reference', 'Selected location reference', 'image']];
const shotFields: Field[] = [
  ['title', 'Shot title'], ['order', 'Cut order', 'number'], ['scene', 'Scene'], ['prompt', 'Motion and camera prompt', 'area'],
  ['character', 'Speaking or featured character', 'character'], ['location', 'Location', 'location'],
  ['dialogue', 'Dialogue', 'area'], ['frames', 'Native frames (16, 24, 32)', 'number'],
  ['reference', 'Shot-specific reference', 'image'],
];

async function api<T>(url: string, method = 'GET', data?: unknown): Promise<T> {
  const response = await fetch('/api/' + url, {
    method,
    headers: data === undefined ? undefined : {'Content-Type': 'application/json'},
    body: data === undefined ? undefined : JSON.stringify(data),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : JSON.stringify(result.detail));
  return result;
}

const media = (name: Scalar) => '/media/' + encodeURIComponent(name);
const title = (row: Row) => String(row.body.title || 'Untitled');
const episodeLabel = (row: Row) => title(row) + (row.kind === 'episode' && row.body.episode_role === 'production_test' ? ' [Production test]' : '');
const list = (parent = '', kind?: string) => api<Row[]>('records?' + new URLSearchParams({parent, ...(kind ? {kind} : {})}));

function Select({label, value, rows, onChange}: {
  label: string; value: string; rows: Row[]; onChange: (value: string) => void;
}) {
  return <label>{label}<select value={value} onChange={e => onChange(e.target.value)}>
    <option value="">Select {label.toLowerCase()}</option>
    {rows.map(r => <option key={r.id} value={r.id}>{r.kind === "shot" ? `Shot ${String(r.body.order || "?").padStart(2,"0")} — ` : ""}{episodeLabel(r)}</option>)}
  </select></label>;
}

function Player({kind, name}: {kind: string; name: Scalar}) {
  if (!name) return null;
  if (kind === 'image') return <img className="reference" src={media(name)} alt="Selected reference"/>;
  if (kind === 'audio') return <audio controls src={media(name)}/>;
  return <video controls preload="metadata" playsInline src={media(name)}/>;
}

function Editor({row, fields, choices, save, action, report}: {
  row: Row; fields: Field[]; choices: Record<string, [string, string][]>;
  save: (row: Row, body: Body) => Promise<Row>; action?: {label: string; run: () => Promise<void>};
  report: (message: string) => void;
}) {
  const [body, setBody] = useState(row.body);
  const [revision, setRevision] = useState(row.revision);
  const [busy, setBusy] = useState(false);
  useEffect(() => { setBody(row.body); setRevision(row.revision); }, [row.id, row.revision]);
  const change = (key: string, value: Scalar) => setBody(current => ({...current, [key]: value}));
  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      const updated = await save({...row, revision}, body);
      setRevision(updated.revision);
    } catch (error) { report(String(error)); }
    finally { setBusy(false); }
  }
  async function upload(key: string, file: File) {
    setBusy(true);
    try {
      const ext = file.name.split('.').pop()?.toLowerCase();
      const response = await fetch('/api/upload/' + ext, {method: 'POST', body: file});
      const result = await response.json();
      if (!response.ok) throw new Error(JSON.stringify(result.detail));
      change(key, result.name);
      report('Media uploaded. Save changes to select it.');
    } catch (error) { report(String(error)); }
    finally { setBusy(false); }
  }
  return <form className="panel editor" onSubmit={submit}>
    <h2>{title(row)}</h2>
    <div className="field-grid">
      {fields.map(([key, label, kind]) => <label key={key} className={kind === 'area' || kind === 'video' ? 'wide' : ''}>
        {label}
        {kind === 'area' ? <textarea value={body[key] ?? ''} onChange={e => change(key, e.target.value)}/>
        : kind && choices[kind] ? <select value={body[key] ?? ''} onChange={e => change(key, e.target.value)}>
          <option value="">{kind === 'episode_role' ? 'Canonical episode (default)' : 'Select ' + label.toLowerCase()}</option>
          {choices[kind].map(([value, name]) => <option key={value} value={value}>{name}</option>)}
        </select>
        : kind && ['image', 'audio', 'video'].includes(kind) ? <>
          <Player kind={kind} name={body[key]}/>
          {key === 'reference' && body.references && <select aria-label="Saved references"
            value={body[key] || ''} onChange={e => change(key, e.target.value)}>
            <option value="">Select a saved reference</option>
            {String(body.references).split('\n').filter(Boolean).map((reference, index) =>
              <option key={reference} value={reference}>Reference {index + 1} · {reference.slice(0, 8)}</option>)}
          </select>}
          <input type="file" accept={kind + '/*'} onChange={e => {
            const file = e.currentTarget.files?.[0];
            if (file) void upload(key, file);
          }}/>
          {body[key] && <button type="button" className="subtle" onClick={() => change(key, '')}>Clear selection</button>}
        </> : <input type={kind === 'number' ? 'number' : 'text'} min={kind === 'number' ? 0 : undefined}
          step={key.endsWith('_point') ? '0.01' : undefined}
          value={body[key] ?? ''} required={key === 'title'} onChange={e => change(key, e.target.value)}/>}
      </label>)}
    </div>
    <div className="actions"><button className="primary" disabled={busy}>Save changes</button>
      {action && <button type="button" disabled={busy} onClick={() => void action.run().catch(e => report(String(e)))}>{action.label}</button>}
    </div>
  </form>;
}

function App() {
  const [tab, setTab] = useState('Dashboard');
  const [aiUpscale, setAiUpscale] = useState(false);
  const [series, setSeries] = useState<Row[]>([]);
  const [cast, setCast] = useState<Row[]>([]);
  const [locations, setLocations] = useState<Row[]>([]);
  const [seasons, setSeasons] = useState<Row[]>([]);
  const [episodes, setEpisodes] = useState<Row[]>([]);
  const [shots, setShots] = useState<Row[]>([]);
  const [jobs, setJobs] = useState<Job[]>([]);
  const [status, setStatus] = useState<Status>({});
  const [project, setProject] = useState(localStorage.getItem('series') ?? '');
  const [season, setSeason] = useState('');
  const [episode, setEpisode] = useState('');
  const [item, setItem] = useState('');
  const [batch, setBatch] = useState<string[]>([]);
  const [notice, report] = useState('');
  const [newTitle, setNewTitle] = useState('');

  const active = series.find(r => r.id === project);
  const activeSeason = seasons.find(r => r.id === season);
  const activeEpisode = episodes.find(r => r.id === episode);
  const shot = shots.find(r => r.id === item) ?? shots[0];
  const choices: Record<string, [string, string][]> = {
    episode_role: [['canonical', 'Canonical episode'], ['production_test', 'Production test']],
    character: cast.map(r => [r.id, title(r)]),
    location: locations.map(r => [r.id, title(r)]),
    voice: (status.voices ?? ['af_heart', 'am_michael']).map(v => [v, v]),
    model: (status.ollama?.models ?? []).map(v => [v, v]),
    quality: [['wan_standard', 'Wan Standard · 640×352 · 20 steps'], ['wan_high', 'Wan High Quality · 832×480 · 30 steps'], ['wan_optimized', 'Wan Optimized (trial) · 832×480 · 8 steps + RIFE'], ['wan_cinema', 'Wan Cinema · 1024×576 · 30 steps'], ['wan_ultra', 'Wan Cinema Ultra · 1280×704 · 30 steps'], ['preview', 'AnimateDiff Preview · 512×288 · 12 steps'], ['quality', 'AnimateDiff Quality · 640×360 · 20 steps'], ['cinema', 'AnimateDiff Cinema · 768×432 · 24 steps']],
    wan_mode: [['text', 'Text-to-Video (verified)'], ['image', 'Image-to-Video (experimental)']],
    wan_frames: [['49', '49 frames · 2.04 s (verified)'], ['121', '121 frames · 5.04 s (experimental)'], ['241', '241 frames · 10.04 s (experimental)']],
  };

  useEffect(() => {
    let live = true;
    void list().then(rows => {
      if (!live) return;
      setSeries(rows);
      setProject(current => rows.some(r => r.id === current) ? current : rows[0]?.id ?? '');
    }).catch(e => report(String(e)));
    void api<Status>('status').then(setStatus).catch(e => report(String(e)));
    return () => { live = false; };
  }, []);
  useEffect(() => {
    let live = true;
    setCast([]); setLocations([]); setSeasons([]); setSeason(''); setBatch([]);
    if (project) {
      localStorage.setItem('series', project);
      void Promise.all([list(project, 'character'), list(project, 'location'), list(project, 'season')])
        .then(([c, l, s]) => { if (live) {setCast(c); setLocations(l); setSeasons(s); setSeason(s[0]?.id ?? '');} })
        .catch(e => report(String(e)));
    }
    return () => { live = false; };
  }, [project]);
  useEffect(() => {
    let live = true;
    setEpisodes([]); setEpisode('');
    if (season) void list(season, 'episode').then(rows => {
      if (live) {setEpisodes(rows); setEpisode(rows[0]?.id ?? '');}
    }).catch(e => report(String(e)));
    return () => { live = false; };
  }, [season]);
  useEffect(() => {
    let live = true;
    setShots([]); setItem('');
    if (episode) void list(episode, 'shot').then(rows => {if (live) setShots(rows);}).catch(e => report(String(e)));
    return () => { live = false; };
  }, [episode]);
  useEffect(() => {
    let live = true;
    const poll = () => void api<Job[]>('jobs').then(rows => {if (live) setJobs(rows);}).catch(e => report(String(e)));
    poll();
    const timer = window.setInterval(poll, 2000);
    return () => { live = false; window.clearInterval(timer); };
  }, []);

  const setters: Record<string, React.Dispatch<React.SetStateAction<Row[]>>> = {
    series: setSeries, character: setCast, location: setLocations, season: setSeasons,
    episode: setEpisodes, shot: setShots,
  };
  async function make(kind: string, parent: string, body: Body) {
    const row = await api<Row>('records', 'POST', {kind, parent, body});
    setters[kind](current => [...current, row]);
    return row;
  }
  async function save(row: Row, body: Body) {
    const updated = await api<Row>('records/' + row.id, 'PUT', {...row, body});
    setters[row.kind](rows => rows.map(r => r.id === updated.id ? updated : r)
      .sort((a, b) => Number(a.body.order ?? 0) - Number(b.body.order ?? 0)));
    report('Changes saved.');
    return updated;
  }
  async function refresh() {
    const pending: Promise<unknown>[] = [list().then(setSeries), api<Status>('status').then(setStatus)];
    if (project) pending.push(list(project, 'character').then(setCast), list(project, 'location').then(setLocations),
      list(project, 'season').then(setSeasons));
    if (season) pending.push(list(season, 'episode').then(setEpisodes));
    if (episode) pending.push(list(episode, 'shot').then(setShots));
    await Promise.all(pending);
    report('Studio refreshed.');
  }
  async function queue(action: string, ids: string[], force = false) {
    await api('jobs', 'POST', {action, ids, force});
    report('Job queued. Open Production Queue to follow progress.');
  }
  function invoke(task: () => Promise<unknown>) {void task().catch(e => report(String(e)));}
  function editor(row: Row, fields: Field[], action?: {label: string; run: () => Promise<void>}) {
    return <Editor key={row.id + tab} row={row} fields={fields} choices={choices} save={save} report={report} action={action}/>;
  }
  function add(kind: string, parent: string, rows: Row[], select: (id: string) => void) {
    return <button onClick={() => invoke(async () => {
      const n = Math.max(0, ...rows.filter(r => kind !== 'episode' || r.body.episode_role !== 'production_test').map(r => Number(r.body.order ?? 0))) + 1;
      const label = kind[0].toUpperCase() + kind.slice(1);
      const row = await make(kind, parent, {title: label + ' ' + n, order: n, ...(kind === 'shot' ? {frames: 24} : {})});
      select(row.id);
    })}>+ Add {kind}</button>;
  }
  const episodePicker = <div className="pickers">
    <Select label="Season" value={season} rows={seasons} onChange={setSeason}/>
    <Select label="Episode" value={episode} rows={episodes} onChange={setEpisode}/>
  </div>;
  const shotPicker = <Select label="Shot" value={shot?.id ?? ''} rows={shots} onChange={setItem}/>;

  function content() {
    if (tab === 'Dashboard') return <>
      <section className="hero"><div className="eyebrow">LOCAL PRODUCTION WORKSPACE</div>
        <h2>{active ? title(active) : 'Your next production'}</h2>
        <p>{active?.body.prompt || 'Create a series to start planning your production.'}</p>
        <div className="actions"><button className="primary" onClick={() => setTab('Series Manager')}>Manage series</button>
        <button onClick={() => setTab('Production Queue')}>Open queue</button></div>
      </section>
      <div className="metrics">{[['Series', series.length], ['Cast', cast.length], ['Seasons', seasons.length],
        ['Active jobs', jobs.filter(j => ['queued', 'running', 'pausing'].includes(j.state)).length]]
        .map(([name, value]) => <div className="panel metric" key={name}><strong>{value}</strong><span>{name}</span></div>)}</div>
      <section className="panel"><h2>Projects</h2><div className="cards">{series.map(r =>
        <button className="project-card" key={r.id} onClick={() => {setProject(r.id); setTab('Series Manager');}}>
          <strong>{title(r)}</strong><span>{r.body.genre || 'Series'}</span></button>)}</div></section>
    </>;
    if (tab === 'Settings') return <section className="panel"><h2>Local engines</h2>
      <dl><dt>ComfyUI</dt><dd>{status.comfy?.online ? 'Online · Wan 2.2 / AnimateDiff · selectable quality' : 'Offline'}</dd>
      <dt>Ollama</dt><dd>{status.ollama?.online ? status.ollama.models?.join(', ') || 'No models' : 'Offline'}</dd>
      <dt>Speech</dt><dd>Kokoro English · af_heart and am_michael</dd>
      <dt>Lip sync</dt><dd>{status.lipSync}</dd></dl>
      {active && editor(active, [['model', 'Series writing model', 'model']])}
    </section>;
    if (tab === 'Production Queue') return <section className="panel">
      <h2>Jobs</h2><p>Pause and cancel take effect after the current item finishes. Refresh the studio to load generated media into open editors.</p>
      {jobs.length === 0 && <p>No jobs queued.</p>}
      {jobs.map(j => <article className="job" key={j.id}>
        <div><strong>{j.action}</strong> <span className="pill">{j.state}</span>
        {j.label && <div>{j.label}</div>}
        <small>{j.cursor} / {JSON.parse(j.targets).length} completed</small>
        {j.error && <pre>{j.error}</pre>}</div>
        <div className="actions">{(['pause', 'resume', 'cancel'] as const).filter(command => ({
          pause: ['queued', 'running'], resume: ['paused', 'failed'],
          cancel: ['queued', 'running', 'pausing', 'paused', 'failed'],
        }[command].includes(j.state))).map(command => <button key={command}
          onClick={() => invoke(async () => {
            await api('jobs/' + j.id + '/' + command, 'POST');
            setJobs(await api<Job[]>('jobs'));
          })}>{command}</button>)}</div>
      </article>)}
    </section>;
    if (tab === 'Series Manager') return <>
      <form className="panel pickers" onSubmit={e => {e.preventDefault(); invoke(async () => {
        const r = await make('series', '', {title: newTitle.trim(), seasons: 1, episodes: 1, duration: 60,
          language: 'English', width: 1920, height: 1080, fps: 24});
        setProject(r.id); setNewTitle('');
      });}}>
        <label>New series title<input required value={newTitle} onChange={e => setNewTitle(e.target.value)}/></label>
        <button className="primary" disabled={!newTitle.trim()}>Create series</button>
      </form>
      {active && editor(active, seriesFields)}
      {active && <section className="panel"><h2>Persistent Series Bible</h2>
        <p>Save changes above before approving. Only saved text is approved. Script Studio uses the approved Bible until you approve a new version. Existing series without approval continue using saved draft text.</p>
        <p>Approved version: {Number(active.body.bible_version || 0) || 'Not approved'}</p>
        {active.body.bible_approved && <details><summary>View approved Bible</summary><pre style={{whiteSpace: 'pre-wrap'}}>{JSON.stringify(active.body.bible_approved, null, 2)}</pre></details>}
        <button disabled={!String(active.body.bible || '').trim()} onClick={() => invoke(async () => {
          if (!window.confirm('Approve the last saved Series Bible? Unsaved edits are not included and will be discarded on refresh.')) return;
          const updated = await api<Row>('series/' + active.id + '/bible/approve', 'POST', {revision: active.revision});
          setSeries(rows => rows.map(r => r.id === updated.id ? updated : r));
          report('Series Bible approved. Version ' + updated.body.bible_version);
        })}>Approve saved Series Bible</button>
      </section>}
      {active && <section className="panel"><h2>Persistent World State</h2>
        <p>Save changes before approval. Only saved memory is approved. Record its story as-of point.</p>
        <p>Approved version: {Number(active.body.world_version || 0) || 'Not approved'}</p>
        {active.body.world_approved && <details><summary>View approved memory</summary><pre style={{whiteSpace: 'pre-wrap'}}>{JSON.stringify(active.body.world_approved, null, 2)}</pre></details>}
        <button disabled={!String(active.body.world_as_of || '').trim()} onClick={() => invoke(async () => {
          if (!window.confirm('Approve saved world memory? Unsaved edits will be discarded.')) return;
          const updated = await api<Row>('series/' + active.id + '/world/approve', 'POST', {revision: active.revision});
          setSeries(rows => rows.map(r => r.id === updated.id ? updated : r));
          report('Memory approved. Version ' + updated.body.world_version);
        })}>Approve saved world memory</button>
      </section>}
    </>;
    if (!active) return <p>Create or select a series to continue.</p>;
    if (tab === 'Character Studio' || tab === 'Location Studio') {
      const character = tab === 'Character Studio';
      const group = character ? cast : locations;
      const row = group.find(r => r.id === item) ?? group[0];
      return <><div className="pickers">
        <Select label={character ? 'Character' : 'Location'} value={row?.id ?? ''} rows={group} onChange={setItem}/>
        {add(character ? 'character' : 'location', project, group, setItem)}</div>
        {row && editor(row, character ? characterFields : locationFields,
          {label: 'Generate new reference', run: () => queue('reference', [row.id])})}
        {character && row && <section className="panel"><h2>Persistent Character &amp; Relationship Memory</h2>
          <p>Save changes before approval. Only saved memory is approved. Visual identity and voice remain in the existing character record. Record the episode or scene at which this memory applies.</p>
          <p>Approved version: {Number(row.body.memory_version || 0) || 'Not approved'}</p>
          {row.body.memory_approved && <details><summary>View approved memory</summary><pre style={{whiteSpace: 'pre-wrap'}}>{JSON.stringify(row.body.memory_approved, null, 2)}</pre></details>}
          <button disabled={!String(row.body.memory_as_of || '').trim()} onClick={() => invoke(async () => {
            if (!window.confirm('Approve saved character memory? Unsaved edits will be discarded.')) return;
            const updated = await api<Row>('character/' + row.id + '/memory/approve', 'POST', {revision: row.revision});
            setCast(rows => rows.map(r => r.id === updated.id ? updated : r));
            report('Character memory approved. Version ' + updated.body.memory_version);
          })}>Approve saved character memory</button>
        </section>}

      {!character && row && <section className="panel"><h2>Persistent Location Memory</h2>
        <p>Save changes before approval. Only saved memory is approved. Record its story as-of point.</p>
        <p>Approved version: {Number(row.body.location_version || 0) || 'Not approved'}</p>
        {row.body.location_approved && <details><summary>View approved memory</summary><pre style={{whiteSpace: 'pre-wrap'}}>{JSON.stringify(row.body.location_approved, null, 2)}</pre></details>}
        <button disabled={!String(row.body.memory_as_of || '').trim()} onClick={() => invoke(async () => {
          if (!window.confirm('Approve saved location memory? Unsaved edits will be discarded.')) return;
          const updated = await api<Row>('location/' + row.id + '/location/approve', 'POST', {revision: row.revision});
          setLocations(rows => rows.map(r => r.id === updated.id ? updated : r));
          report('Memory approved. Version ' + updated.body.location_version);
        })}>Approve saved location memory</button>
      </section>}
      </>;
    }
    if (tab === 'Seasons & Episodes') return <>
      {episodePicker}<div className="actions">{add('season', project, seasons, setSeason)}
        {activeSeason && add('episode', activeSeason.id, episodes, setEpisode)}</div>
      {activeSeason && editor(activeSeason, [['title', 'Season title'], ['order', 'Season number', 'number'], ['arc', 'Season arc', 'area'], ['arc_count', 'Number of episodes (10–15; default 12)', 'number'], ['arc_minutes', 'Target episode duration in minutes (5–15; default 10)', 'number'], ['arc_editorial_notes', 'Editorial revision directives (one line: episode number: instruction)', 'area']])}
      {activeSeason && <section className="panel"><h2>Automatic Season Story Arc</h2>
        <p>Save season settings and episode roles before generating. Production tests are excluded from season chronology but remain available for production. Plans do not modify existing episodes or media. Planned events are not established canon.</p>
        <p>Canonical episodes: {episodes.filter(r => r.body.episode_role !== 'production_test').length} | Production tests: {episodes.filter(r => r.body.episode_role === 'production_test').length}</p>
        <p>Approved version: {Number(activeSeason.body.arc_version || 0) || 'Not approved'}</p>
        <button disabled={jobs.some(j => ['season_arc','season_quality','season_revision'].includes(j.action) && ['queued','running','pausing','cancelling'].includes(j.state))} onClick={() => invoke(() => queue('season_arc', [activeSeason.id]))}>Generate Season Story Arc with Ollama</button>
        <button onClick={() => invoke(refresh)}>Refresh plan</button>
        {activeSeason.body.arc_draft && <details open><summary>View generated draft</summary><pre style={{whiteSpace:'pre-wrap'}}>{JSON.stringify(activeSeason.body.arc_draft, null, 2)}</pre></details>}
        <h3>Season Story Quality Review</h3>
        <p>Review the saved draft without changing it. Model findings and lexical similarity flags require human verification. A completed review is not a quality guarantee.</p>
        <button disabled={!activeSeason.body.arc_draft || jobs.some(j => ['season_arc','season_quality','season_revision'].includes(j.action) && ['queued','running','pausing','cancelling'].includes(j.state))} onClick={() => invoke(() => queue('season_quality', [activeSeason.id]))}>Review saved season draft with Ollama</button>
        {activeSeason.body.arc_quality_report && <details open><summary>View season quality report</summary><pre style={{whiteSpace:'pre-wrap'}}>{JSON.stringify(activeSeason.body.arc_quality_report, null, 2)}</pre></details>}
        <h3>Targeted Story Revision</h3>
        <p>Save editorial directives in the season editor above. Review the current draft first. Revision starts at the earliest flagged episode and reconciles all later episodes. The old draft and report are archived; the revised draft needs a new review and human approval.</p>
        <button disabled={!activeSeason.body.arc_quality_report || jobs.some(j => ['season_arc','season_quality','season_revision'].includes(j.action) && ['queued','running','pausing','cancelling'].includes(j.state))} onClick={() => invoke(async () => {
          if (!window.confirm('Revise saved season draft? Existing episodes and media will not change.')) return;
          await queue('season_revision', [activeSeason.id]);
        })}>Revise saved season draft with Ollama</button>
        <h3>Editorial JSON Import</h3>
        <p>Import an externally revised plan bound to the current draft. Original draft and report are archived. Run a new quality review before approval.</p>
        <input type="file" accept=".json,application/json" disabled={!activeSeason.body.arc_draft || jobs.some(j => ['queued','running','pausing','cancelling'].includes(j.state))} onChange={e => {
          const file = e.currentTarget.files?.[0]; e.currentTarget.value = '';
          if (!file) return;
          invoke(async () => {
            if (file.size > 2000000) throw new Error('Editorial JSON exceeds 2 MB');
            const payload = JSON.parse((await file.text()).replace(/^\uFEFF/, ''));
            if (!window.confirm('Import editorial draft? Existing episodes and media will not change. A fresh quality review is required.')) return;
            const updated = await api<Row>('season/' + activeSeason.id + '/arc/import', 'POST', {revision:activeSeason.revision,source_sha256:payload.source_sha256,plan:payload.plan});
            setSeasons(rows => rows.map(r => r.id === updated.id ? updated : r));
            report('Editorial draft imported. Review before approval.');
          });
        }}/>
        {activeSeason.body.arc_revision_archive && <details><summary>View previous draft and quality report</summary><pre style={{whiteSpace:'pre-wrap'}}>{JSON.stringify(activeSeason.body.arc_revision_archive, null, 2)}</pre></details>}
        <button disabled={!activeSeason.body.arc_draft} onClick={() => invoke(async () => {
          if (!window.confirm('Approve saved season plan? Existing episodes will not be modified.')) return;
          const updated = await api<Row>('season/' + activeSeason.id + '/arc/approve', 'POST', {revision: activeSeason.revision});
          setSeasons(rows => rows.map(r => r.id === updated.id ? updated : r));
          report('Season plan approved. Version ' + updated.body.arc_version);
        })}>Approve saved season plan</button>
        {activeSeason.body.arc_approved && <details><summary>View approved season plan</summary><pre style={{whiteSpace:'pre-wrap'}}>{JSON.stringify(activeSeason.body.arc_approved, null, 2)}</pre></details>}
        {activeSeason.body.arc_approved && <button disabled={jobs.some(j => ['queued','running','pausing','cancelling'].includes(j.state))} onClick={() => invoke(async () => {
          if (!window.confirm('Create the next missing canonical episode from the approved plan? Existing episodes and media will not change.')) return;
          const row = await api<Row>('season/' + activeSeason.id + '/episode/next', 'POST', {revision:activeSeason.revision});
          await refresh(); setEpisode(row.id); setTab('Script Studio');
          report('Planned episode created: ' + title(row));
        })}>Create next approved episode</button>}
      </section>}
      {activeEpisode && editor(activeEpisode, [['title', 'Episode title'], ['order', 'Episode number', 'number'],
        ['episode_role', 'Episode role', 'episode_role'], ['summary', 'Summary', 'area'], ['canon', 'Continuity updates', 'area']])}
      {episodes.length > 0 && <section className="panel"><h2>Batch production</h2>
        <div className="checks">{episodes.map(r => <label key={r.id}><input type="checkbox" checked={batch.includes(r.id)}
          onChange={e => setBatch(e.target.checked ? [...batch, r.id] : batch.filter(id => id !== r.id))}/>{title(r)}</label>)}</div>
        <button disabled={!batch.length} onClick={() => invoke(() => queue('video', batch))}>Queue selected episodes</button>
      </section>}
    </>;
    if (!activeEpisode) return <>{episodePicker}<p>Add an episode in Seasons &amp; Episodes.</p></>;
    if (tab === 'Script Studio') {
      const planned = !!activeSeason?.body.arc_approved && activeEpisode.body.episode_role !== 'production_test';
      const protectedEpisode = !!shots.length || !!activeEpisode.body.script || !!activeEpisode.body.canon || !!activeEpisode.body.export;
      const busy = jobs.some(j => ['queued','running','pausing','cancelling'].includes(j.state));
      const draft = activeEpisode.body.full_episode_draft as unknown as {engine:string; target_seconds:number; planned_frames:number; arc_version:number; outline:unknown[]; screenplay?:unknown[]; screenplay_engine?:string; editorial_findings?:string[]; shots:Array<{order:number;title:string;scene:string;prompt:string;character:string;location:string;dialogue:string}>} | undefined;
      return <>{episodePicker}{editor(activeEpisode, [
        ['script', 'Screenplay', 'area'], ['summary', 'Episode summary', 'area'], ['canon', 'Continuity updates', 'area']],
        planned ? undefined : {label: 'Draft scene with Ollama', run: () => queue('script', [episode])})}
        {planned && <section className="panel"><h2>Full Episode Script &amp; Storyboard</h2>
          <p>Write a complete screenplay first, then direct shots from its locked dialogue and actions. Existing shots and media are protected. Drafting does not render video or establish canon. Save edits before generating. Review before applying.</p>
          <p>Choose Wan High or Wan Optimized when applying. Both target 121 final frames per shot at 24 FPS. Spoken lines must be timing-checked before rendering.</p>
          {protectedEpisode && <p>Existing production protected. Create or select an empty approved episode.</p>}
          <div className="actions"><button disabled={busy || protectedEpisode} onClick={() => invoke(() => queue('episode_script',[episode]))}>Generate screenplay then storyboard with Ollama</button>
          <button onClick={() => invoke(refresh)}>Refresh draft</button></div>
          <h3>Editorial Screenplay &amp; Storyboard Import</h3>
          <button disabled={!draft} onClick={() => invoke(async () => {
            const source=await api<unknown>('episode/'+activeEpisode.id+'/script/source');
            const url=URL.createObjectURL(new Blob([JSON.stringify(source,null,2)],{type:'application/json'}));
            const link=document.createElement('a'); link.href=url; link.download='Episode_Source_'+activeEpisode.id+'.json'; link.click(); URL.revokeObjectURL(url);
          })}>Export exact source draft (UTF-8)</button>
          <p>Import a reviewed scene and shot plan bound to the current saved draft. Original draft is archived; no shots or media are created until Apply.</p>
          <input type="file" accept=".json,application/json" disabled={busy || protectedEpisode || !draft} onChange={e => {
            const file=e.currentTarget.files?.[0]; e.currentTarget.value=''; if (!file) return;
            invoke(async () => {
              if (file.size > 2000000) throw new Error('Editorial JSON exceeds 2 MB');
              const payload=JSON.parse((await file.text()).replace(/^\uFEFF/, ''));
              if (!window.confirm('Import editorial screenplay and storyboard? The original draft will be archived. No media will change.')) return;
              await api<Row>('episode/'+activeEpisode.id+'/script/import','POST',{revision:activeEpisode.revision,source_sha256:payload.source_sha256,outline:payload.outline,raw_scenes:payload.raw_scenes});
              await refresh(); report('Editorial episode draft imported. Review before applying.');
            });
          }}/>
          {draft && <p>Speaking shots: {draft.shots.filter(sh=>sh.dialogue.trim()).length}/{draft.shots.length} | Spoken words: {draft.shots.reduce((n,sh)=>n+(sh.dialogue.trim()?sh.dialogue.trim().split(/\s+/).length:0),0)}. Review story, framing and speech timing before applying.</p>}
          {draft && <><p>Approved season version: {draft.arc_version} | Scenes: {draft.outline.length} | Shots: {draft.shots.length} | Planned duration: {(draft.planned_frames/24).toFixed(2)} s / {draft.target_seconds} s</p>
            {draft.editorial_findings && <details><summary>Editorial checks ({draft.editorial_findings.length} advisory findings)</summary><p>Review story, action, dialogue and framing. These checks do not certify cinematic quality.</p>{draft.editorial_findings.map((finding,i)=><p key={i}>{finding}</p>)}</details>}
            {draft.screenplay && <details><summary>View locked screenplay</summary><pre style={{whiteSpace:'pre-wrap'}}>{JSON.stringify(draft.screenplay,null,2)}</pre></details>}
            <details><summary>View scene outline</summary><pre style={{whiteSpace:'pre-wrap'}}>{JSON.stringify(draft.outline,null,2)}</pre></details>
            <details><summary>View draft storyboard (display names)</summary>{draft.shots.map(sh => <div key={sh.order}><strong>{sh.order}. {sh.title}</strong><p>{sh.scene} | {cast.find(r=>r.id===sh.character)?.body.title || (sh.character || 'No character')} | {locations.find(r=>r.id===sh.location)?.body.title || sh.location}</p><p>{sh.prompt}</p>{sh.dialogue && <p>Dialogue: {sh.dialogue}</p>}</div>)}</details>
            <h3>Cinematic Direction Review</h3>
            <p>Export the direction preview and review framing, eyelines, prop continuity and reference warnings. This does not render or change the saved draft.</p>
            <button disabled={busy || protectedEpisode} onClick={() => invoke(async () => {
              const plan=await api<unknown>('episode/'+activeEpisode.id+'/script/direction');
              const url=URL.createObjectURL(new Blob([JSON.stringify(plan,null,2)],{type:'application/json'}));
              const link=document.createElement('a'); link.href=url; link.download='Direction_Review_'+activeEpisode.id+'.json'; link.click(); URL.revokeObjectURL(url);
            })}>Export cinematic direction review</button>
            <p>Apply a reviewed direction file (Wan Optimized). Creates storyboard only; shot-specific references and warnings still require review before rendering.</p>
            <input type="file" accept=".json,application/json" disabled={busy || protectedEpisode} onChange={e=>{
              const file=e.currentTarget.files?.[0]; e.currentTarget.value=''; if(!file)return;
              invoke(async()=>{
                if(file.size>2000000)throw new Error('Direction review exceeds 2 MB');
                const plan=JSON.parse((await file.text()).replace(/^\uFEFF/,''));
                if(plan.revision!==activeEpisode.revision || typeof plan.direction_sha256!=='string')throw new Error('Direction review stale or invalid');
                if(!window.confirm('Apply reviewed cinematic direction? This creates shots without rendering.'))return;
                await api<Row>('episode/'+activeEpisode.id+'/script/apply','POST',{revision:activeEpisode.revision,quality:'wan_optimized',direction_sha256:plan.direction_sha256});
                await refresh(); report('Directed storyboard applied. Review references before rendering.');
              });
            }}/>
            <button disabled={busy || protectedEpisode} onClick={() => invoke(async () => {
              if (!window.confirm('Apply reviewed draft to this empty episode? This creates storyboard records but does not render media or approve new canon.')) return;
              await api<Row>('episode/' + activeEpisode.id + '/script/apply','POST',{revision:activeEpisode.revision});
              await refresh(); report('Storyboard applied. No media generated.');
            })}>Apply reviewed draft — Wan High</button>
            <button disabled={busy || protectedEpisode} onClick={() => invoke(async () => {
              if (!window.confirm('Apply reviewed draft using Wan Optimized? No media will be generated yet.')) return;
              await api<Row>('episode/'+activeEpisode.id+'/script/apply','POST',{revision:activeEpisode.revision,quality:'wan_optimized'});
              await refresh(); report('Optimized storyboard applied. No media generated.');
            })}>Apply reviewed draft — Wan Optimized</button></>}
        </section>}
      </>;
    }
    if (tab === 'Audio Studio') return <>{episodePicker}{editor(activeEpisode, [
      ['music', 'Music', 'audio'], ['music_volume', 'Music level (%)', 'number'],
      ['ambience', 'Ambience', 'audio'], ['ambience_volume', 'Ambience level (%)', 'number'],
      ['effects', 'Sound effects', 'audio'], ['effects_volume', 'Effects level (%)', 'number']])}
      <section className="panel"><h2>Automatic cinematic audio</h2>
        <p>Local generative AI: ACE-Step 1.5 music and Stable Audio 3 ambience / shot-title sound cues. No procedural fallback. Uses completed timeline clips. Existing audio is replaced only after confirmation. Save pending edits first.</p>
        <button className="primary" onClick={() => {
          if (window.confirm('Generate and replace the three episode audio tracks? Existing media files are retained.'))
            invoke(() => queue('audio', [episode], true));
        }}>Generate AI cinematic audio</button>
      </section></>;
    if (tab === 'Export Studio') return <>{episodePicker}<section className="panel">
      <h2>Episode master</h2><p>{active.body.width || 1920} × {active.body.height || 1080} · {active.body.fps || 24} FPS</p>
      <button onClick={() => invoke(async () => {
        const result = await api<{counts: Record<string, number>; ready_for_ai_export: boolean}>('episode/' + episode + '/readiness');
        const url = URL.createObjectURL(new Blob([JSON.stringify(result,null,2)],{type:'application/json'}));
        const link=document.createElement('a'); link.href=url; link.download='Episode_Readiness_'+episode+'.json'; link.click(); URL.revokeObjectURL(url);
        report('Technical readiness: '+result.counts.ready+'/'+result.counts.shots+' shots. Report downloaded. Visual quality requires review.');
      })}>Download episode readiness report</button>
      <label className="checks"><input type="checkbox" checked={aiUpscale} onChange={e => setAiUpscale(e.target.checked)}/> AI Cinematic Upscale (RealESRGAN FP16)</label>
      {aiUpscale && <p>Requires 832×480 source clips and 1920×1080 / 24 FPS delivery. Tested speed: approximately 1.86 FPS. No fallback. Keep ComfyUI idle; audio mastering remains enabled.</p>}
      <button className="primary" onClick={() => invoke(() => queue(aiUpscale ? 'export_ai' : 'export', [episode]))}>{aiUpscale ? 'Queue AI MP4 export' : 'Queue MP4 export'}</button>
      {activeEpisode.body.upscale_mode && <p>Last completed export: {activeEpisode.body.upscale_mode === 'full_channels_last' ? 'AI Cinematic Upscale' : 'Lanczos'}</p>}
      <Player kind="video" name={activeEpisode.body.export}/>
      <div className="actions">{activeEpisode.body.export && <a download href={media(activeEpisode.body.export)}>Download MP4</a>}
      {activeEpisode.body.subtitles && <a download href={media(activeEpisode.body.subtitles)}>Download subtitles</a>}</div>
    </section></>;
    if (tab === 'Timeline Editor') return <>{episodePicker}<div className="timeline">{shots.map((r, index) =>
      <button className={shot?.id === r.id ? 'selected' : ''} key={r.id} onClick={() => setItem(r.id)}>
        <small>{index + 1}</small><strong>{title(r)}</strong><span>{r.body.synced || r.body.video ? 'Media ready' : 'Needs clip'}</span>
      </button>)}</div>
      {shot && editor(shot, [['order', 'Cut order', 'number'], ['in_point', 'In point (seconds)', 'number'],
        ['out_point', 'Out point (seconds)', 'number'], ['video', 'Replacement moving clip', 'video']])}
    </>;
    return <>{episodePicker}<div className="pickers">{shotPicker}
      {tab === 'Storyboard Editor' && add('shot', episode, shots, setItem)}</div>
      {tab === 'Storyboard Editor' && shot && editor(shot, shotFields)}
      {tab === 'Video Generation' && <>
        <section className="panel"><div className="actions">
          <button className="primary" disabled={!shot} onClick={() => invoke(() => queue('video', [shot.id], true))}>Generate / regenerate shot</button>
          <button disabled={!shot} onClick={() => invoke(() => queue('scene_reference', [shot.id], true))}>Generate scene reference</button>
          <button disabled={!shot?.body.scene} onClick={() => invoke(() => queue('video', shots.filter(r => r.body.scene === shot.body.scene).map(r => r.id)))}>Queue scene</button>
          <button disabled={!shots.length} onClick={() => invoke(() => queue('video', [episode]))}>Queue episode</button></div>
          {shot?.body.direction_notes && <><p>Directed shot: object inserts are generated from the shot description, not the full room image. An optional saved composition anchor may be used for the same actor or prop. Review identity, framing, location and object state before approving.</p>
          <p>Reference review: {shot.body.reference_review_sha256 ? 'Approved (saved reference)' : 'Pending — video generation blocked'}</p>
          <button disabled={!shot.body.reference || jobs.some(j => ['queued','running','pausing','cancelling'].includes(j.state))} onClick={() => invoke(async () => {
            if (!window.confirm('Approve the saved reference after visually checking composition and continuity? Save any edits first.')) return;
            const updated = await api<Row>('shot/' + shot.id + '/reference/approve', 'POST', {revision: shot.revision});
            setShots(rows => rows.map(r => r.id === updated.id ? updated : r));
            report('Saved composition approved.');
          })}>Approve saved composition</button>
          {shot.body.reference && <p><a href={media(shot.body.reference)} download={String(shot.body.reference)}>Download saved reference</a></p>}
          <p>Existing directed video is protected from reference regeneration.</p></>}
          <p>Select a Wan or AnimateDiff engine / quality profile below. Wan Optimized (trial) requires Image-to-Video and 121 final frames; it generates 61 native frames and uses RIFE x2 before lip sync. Other Wan profiles produce native 24 FPS without interpolation; longer clips and Image-to-Video are experimental. Empty Wan mode = Text-to-Video; empty Wan frames = 49. Image-to-Video uses shot reference first, then character, then location. Save changes before generating. Generate scene reference creates a still from the selected character and location. Refresh and inspect Shot-specific reference before regenerating video.</p>
          {shot?.body.native && <p>{shot.body.last_engine} · {shot.body.native} · {shot.body.last_quality} · seed {shot.body.last_seed}</p>}
          {shot?.body.video && <p><a download={String(shot.body.video)} href={media(shot.body.video)}>Download original moving clip (before lip sync)</a></p>}
          {shot?.body.native_video && <><p>Native clip (before interpolation){shot.body.last_quality === 'wan_optimized' ? ' — 61 frames encoded at 24 FPS; plays at twice the intended speed' : ''}</p><Player kind="video" name={shot.body.native_video}/></>}
          {shot?.body.render_seconds && <small>Last generation took {shot.body.render_seconds} seconds.</small>}
          {shot?.body.last_quality === 'wan_optimized' && <p>Wan: {shot.body.wan_seconds} s · RIFE: {shot.body.rife_seconds} s</p>}
        </section>{shot && editor(shot, [['prompt', 'Motion and camera prompt', 'area'], ['quality', 'Engine / quality (empty = series default)', 'quality'], ['wan_mode', 'Wan generation mode', 'wan_mode'], ['wan_frames', 'Wan output frames (optimized requires 121)', 'wan_frames'], ['frames', 'AnimateDiff native frames (16, 24, 32)', 'number'], ['seed', 'Seed (empty = random)', 'number'], ['reference', 'Shot-specific reference', 'image'], ...(shot.body.direction_notes ? [['reference_anchor', 'Optional composition anchor (same actor or prop)', 'image'] as Field] : []), ['video', 'Moving clip', 'video']])}
      </>}
      {tab === 'Voice & Lip Sync' && shot && <>
        <section className="panel">
          <p>Generate English dialogue first for directed Wan shots. Use one visible speaker and a clip long enough for the full recording. No automatic speech truncation.</p>
          <p>{shot.body.speech_seconds != null && `Dialogue: ${shot.body.speech_seconds} s / planned clip: ${shot.body.shot_seconds} s · remaining: ${shot.body.dialogue_headroom_seconds} s`}</p>
          <button className="primary" disabled={!shot.body.video || !shot.body.speech}
            onClick={() => invoke(() => queue('lipsync', [shot.id]))}>Synchronize lips with MuseTalk</button>
        </section>
        {editor(shot, [['dialogue', 'Dialogue', 'area'],
        ['character', 'Speaker', 'character'], ['speech', 'Dialogue audio', 'audio'],
        ['synced', 'Lip-synced clip with dialogue audio', 'video']],
        {label: 'Generate English dialogue', run: () => queue('voice', [shot.id])})}</>}
    </>;
  }
  return <div className="shell">
    <aside><div className="brand"><span>◈</span><div>AI Cinema<strong>STUDIO</strong></div></div>
      <nav aria-label="Studio">{sections.map(([name, icon]) => <button key={name}
        aria-current={name === tab ? 'page' : undefined}
        onClick={() => {setTab(name); report('');}}><span>{icon}</span>{name}</button>)}</nav>
      <div className="local"><i/> Local workspace</div>
    </aside>
    <main><header><div><div className="eyebrow">AI CINEMA STUDIO</div><h1>{tab}</h1></div>
      <div className="pickers"><Select label="Active series" rows={series} value={project} onChange={setProject}/>
      <button onClick={() => invoke(refresh)}>Refresh</button></div>
    </header>{notice && <div className="notice" role="status">{notice}<button onClick={() => report('')} aria-label="Dismiss">×</button></div>}
      <div className="workspace">{content()}</div>
    </main>
  </div>;
}

createRoot(document.getElementById('root')!).render(<App/>);
