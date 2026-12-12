import json
import hashlib
from difflib import SequenceMatcher
import os
import math
import re
import subprocess
import sqlite3
import tempfile
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from media import (COMFY, DATA, MEDIA, OLLAMA, ROOT, asset, comfy_frames, ffmpeg,
                   lip_sync, dialogue_timing, validate_sync_output, lipsync_available, motion, probe, publish, request, voice, VIDEO_FILTER, quality_profile, generation_seed, WAN_PROFILES, wan_motion, generate_portrait, portrait_issue, require_portrait, generate_scene, generate_object_reference)


@contextmanager
def database():
    db = sqlite3.connect(DATA / 'studio.sqlite3', timeout=30)
    db.row_factory = sqlite3.Row
    try:
        with db:
            yield db
    finally:
        db.close()


def initialize():
    with database() as db:
        db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS records (
            id TEXT PRIMARY KEY, parent TEXT NOT NULL, kind TEXT NOT NULL,
            revision INTEGER NOT NULL, body TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS records_parent ON records(parent, kind);
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, action TEXT NOT NULL, state TEXT NOT NULL,
            targets TEXT NOT NULL, cursor INTEGER NOT NULL DEFAULT 0,
            error TEXT NOT NULL DEFAULT '', created REAL NOT NULL
        );
        """)
        db.execute("UPDATE jobs SET state='paused' WHERE state IN ('running','pausing')")
        db.execute("UPDATE jobs SET state='cancelled' WHERE state='cancelling'")
        seed = json.loads((ROOT / 'demo.json').read_text(encoding='utf-8-sig'))
        db.executemany('INSERT OR IGNORE INTO records VALUES (?,?,?,1,?)',
                       [(r['id'], r['parent'], r['kind'], json.dumps(r['body'])) for r in seed])


def row_record(row):
    data = dict(row)
    data['body'] = json.loads(data['body'])
    return data


def get(db, id):
    row = db.execute('SELECT * FROM records WHERE id=?', (id,)).fetchone()
    if row is None:
        raise HTTPException(404, 'Record not found')
    return row_record(row)


def children(db, parent, kind=None):
    rows = db.execute('SELECT * FROM records WHERE parent=? AND (? IS NULL OR kind=?) ORDER BY rowid',
                      (parent, kind, kind))
    records = [row_record(row) for row in rows]
    if kind in {'season', 'episode', 'shot'}:
        records.sort(key=lambda item: int(item['body'].get('order') or 1))
    return records


PARENTS = {'series': None, 'character': 'series', 'location': 'series', 'season': 'series',
           'episode': 'season', 'shot': 'episode'}


class RecordInput(BaseModel):
    parent: str = ''
    kind: str
    body: dict
    revision: int = 0


BIBLE_FIELDS = ('bible', 'canon', 'mysteries', 'states', 'world_rules', 'story_boundaries')
BIBLE_RESERVED = ('bible_approved', 'bible_version')


def bible_snapshot(body):
    return {key: str(body.get(key) or '').strip() for key in BIBLE_FIELDS}


def script_series_context(body):
    result = {key: value for key, value in body.items() if key not in BIBLE_RESERVED}
    approved = body.get('bible_approved')
    if approved:
        result.update(approved)
    return result


CHARACTER_MEMORY_FIELDS = ('personality', 'background', 'relationships', 'development', 'motivations', 'long_term_goals', 'current_objectives', 'known_facts', 'unknown_facts', 'secrets', 'emotional_state', 'physical_state', 'behavioral_rules', 'memory_as_of')
CHARACTER_MEMORY_RESERVED = ('memory_approved', 'memory_version')


def character_memory_snapshot(body):
    return {key: str(body.get(key) or '').strip() for key in CHARACTER_MEMORY_FIELDS}


def script_character_context(record):
    body = record['body']
    result = {key: value for key, value in body.items() if key not in CHARACTER_MEMORY_RESERVED}
    if body.get('memory_approved'):
        result.update(body['memory_approved'])
    result['character_id'] = record['id']
    result['approved_memory_version'] = int(body.get('memory_version') or 0)
    return result


LOCATION_FIELDS = ('location_history', 'geographic_context', 'permanent_layout', 'connected_areas', 'permanent_objects', 'current_condition', 'environmental_state', 'lighting_continuity', 'access_restrictions', 'established_events', 'continuity_rules', 'memory_as_of')
LOCATION_RESERVED = ('location_approved', 'location_version')


def location_snapshot(body):
    return {key: str(body.get(key) or '').strip() for key in LOCATION_FIELDS}


def script_location_context(body):
    result = {key: value for key, value in body.items() if key not in LOCATION_RESERVED}
    if body.get('location_approved'):
        result.update(body['location_approved'])
    result['approved_location_version'] = int(body.get('location_version') or 0)
    return result


WORLD_FIELDS = ('world_as_of', 'story_time', 'time_of_day', 'world_environment', 'world_events', 'world_objects', 'world_constraints')
WORLD_RESERVED = ('world_approved', 'world_version')


def world_snapshot(body):
    return {key: str(body.get(key) or '').strip() for key in WORLD_FIELDS}


def script_world_context(body):
    result = {key: value for key, value in body.items() if key not in WORLD_RESERVED}
    if body.get('world_approved'):
        result.update(body['world_approved'])
    result['approved_world_version'] = int(body.get('world_version') or 0)
    return result


SEASON_ARC_RESERVED = ('arc_draft', 'arc_approved', 'arc_version', 'arc_previous_draft', 'arc_quality_report', 'arc_revision_archive')
ARC_FIELDS = ('title', 'logline', 'synopsis', 'opening_state', 'main_conflict', 'key_events', 'character_development', 'mystery_progression', 'revelations', 'closing_state', 'continuity_requirements', 'cliffhanger')


def validate_arc(plan, count, existing):
    if not isinstance(plan, dict) or not isinstance(plan.get('season_arc'), str) or not plan['season_arc'].strip():
        raise ValueError('Invalid season arc')
    entries = plan.get('episodes')
    if not isinstance(entries, list) or len(entries) != count:
        raise ValueError('Wrong episode count in generated plan')
    clean = []
    for number, entry in enumerate(entries, 1):
        if not isinstance(entry, dict) or type(entry.get('number')) is not int or entry['number'] != number:
            raise ValueError('Episode numbers must be consecutive')
        invalid = [k for k in ARC_FIELDS if not isinstance(entry.get(k), str) or not entry[k].strip() or len(entry[k]) > 6000]
        if invalid:
            raise ValueError(f'Invalid episode fields: {number}: {", ".join(invalid)} (expected nonempty strings)')
        row = {k: entry[k].strip() for k in ARC_FIELDS}
        if number in existing and row['title'] != existing[number]:
            raise ValueError(f'Existing episode title must be preserved: {number}')
        clean.append(dict(row, number=number))
    return {'season_arc': plan['season_arc'].strip(), 'episodes': clean}


def arc_json_schema(count):
    text = {'type': 'string', 'minLength': 1, 'maxLength': 6000}
    return {'type': 'object', 'required': ['season_arc', 'episodes'], 'additionalProperties': False,
            'properties': {'season_arc': {'type': 'string', 'minLength': 1},
                           'episodes': {'type': 'array', 'minItems': count, 'maxItems': count,
                                        'items': {'type': 'object', 'additionalProperties': False,
                                                  'required': ['number', *ARC_FIELDS],
                                                  'properties': {'number': {'type': 'integer', 'minimum': 1, 'maximum': count},
                                                                 **{key: dict(text) for key in ARC_FIELDS}}}}}}


STORY_ENGINE = 'multi_stage_v3'
FOUNDATION_FIELDS = ('central_mystery', 'actual_answer', 'signal_or_story_mechanism', 'stakes', 'theme', 'character_arcs', 'relationship_arc', 'opening', 'escalation', 'midpoint', 'crisis', 'finale', 'remaining_mystery')
STORY_DISTINCT_FIELDS = ('logline', 'synopsis', 'main_conflict', 'key_events', 'character_development', 'revelations', 'closing_state', 'cliffhanger')


def story_schema(fields):
    return {'type': 'object', 'additionalProperties': False, 'required': list(fields),
            'properties': {k: {'type': 'string', 'minLength': 1, 'maxLength': 4000} for k in fields}}


def story_normalize(value):
    return ' '.join(re.findall(r"\w+", value.casefold()))


def story_quality(entry, prior):
    issues = []
    for key in ARC_FIELDS:
        value = entry.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > 4000:
            issues.append('invalid ' + key)
    if issues:
        return issues
    for key in ('synopsis', 'key_events', 'character_development', 'revelations', 'closing_state'):
        if len(story_normalize(entry[key]).split()) < 12:
            issues.append(key + ' needs concrete detail (at least 12 words)')
    for old in prior:
        for key in ('title', *STORY_DISTINCT_FIELDS):
            if story_normalize(entry[key]) == story_normalize(old[key]):
                issues.append(f'{key} repeats episode {old["number"]}')
    return issues


def story_generate(model, prompt, schema, stage, predict=1800):
    result = request(OLLAMA, '/api/generate', {'model': model, 'prompt': prompt, 'format': schema,
                     'stream': False, 'keep_alive': 0, 'options': {'num_predict': predict, 'num_ctx': 16384,
                     'temperature': 0.35}}, timeout=900)
    if result.get('done_reason') == 'length':
        raise ValueError(stage + ': output reached generation limit')
    try:
        value = json.loads(result['response'])
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(stage + ': invalid JSON') from exc
    if not isinstance(value, dict):
        raise ValueError(stage + ': expected object')
    return value


def story_text_fields(value, fields):
    invalid = [k for k in fields if not isinstance(value.get(k), str) or not value[k].strip() or len(value[k]) > 4000]
    if invalid:
        raise ValueError('Invalid fields: ' + ', '.join(invalid))
    return {k: value[k].strip() for k in fields}


def story_context_text(context):
    # Keep approved narrative memories; avoid feeding technical generation prompts or misleading shot IDs as speaker facts.
    series = context['series']
    reduced = {'series': {k: series.get(k) for k in ('title', 'genre', 'style', *BIBLE_FIELDS, *WORLD_FIELDS)},
               'characters': [{k:r.get(k) for k in ('title', 'character_id', *CHARACTER_MEMORY_FIELDS)} for r in context['characters']],
               'locations': [{k:r.get(k) for k in ('title', 'description', *LOCATION_FIELDS)} for r in context['locations']],
               'season': {k:context['season'].get(k) for k in ('title','order','arc')}, 'existing_episodes': []}
    for ep in context['existing_episodes']:
        reduced['existing_episodes'].append({**{k:v for k,v in ep.items() if k != 'shots'},
            'shots': [{k:sh.get(k) for k in ('title','scene','dialogue','order')} for sh in ep['shots']]})
    return json.dumps(reduced, ensure_ascii=False)


BEAT_FIELDS = ('event', 'evidence', 'decision', 'consequence')


def validate_beat_map(value, count):
    beats = value.get('beats') if isinstance(value, dict) else None
    if not isinstance(beats, list) or len(beats) != count:
        raise ValueError('Beat map must contain exactly the requested number of episodes')
    clean = []
    for number, beat in enumerate(beats, 1):
        if not isinstance(beat, dict) or type(beat.get('number')) is not int or beat['number'] != number:
            raise ValueError('Beat map numbers must be consecutive')
        row = story_text_fields(beat, BEAT_FIELDS)
        for key in BEAT_FIELDS:
            if len(story_normalize(row[key]).split()) < 6:
                raise ValueError(f'Beat {number}: {key} lacks detail')
            if any(story_normalize(row[key]) == story_normalize(old[key]) for old in clean):
                raise ValueError(f'Beat {number}: {key} repeats an earlier beat')
        clean.append(dict(row, number=number))
    return clean


def beat_schema(count):
    item = story_schema(BEAT_FIELDS)
    item['required'].append('number')
    item['properties']['number'] = {'type':'integer','minimum':1,'maximum':count}
    return {'type':'object','required':['beats'],'additionalProperties':False,
            'properties':{'beats':{'type':'array','minItems':count,'maxItems':count,'items':item}}}


def story_checkpoint_path(season_id, model, context, count, minutes, existing):
    fingerprint = hashlib.sha256(json.dumps([STORY_ENGINE, season_id, model, context, count, minutes, existing],
        sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
    return DATA / 'story_checkpoints' / (fingerprint + '.json')


def save_story_checkpoint(path, foundation, beats, entries, corrections, reviews):
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
    try:
        with temp.open('w', encoding='utf-8') as stream:
            json.dump(dict(foundation=foundation, beats=beats, entries=entries, corrections=corrections, reviews=reviews), stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def load_story_checkpoint(path, count, existing):
    if path is None or not path.exists():
        return None
    value = json.loads(path.read_text(encoding='utf-8'))
    foundation = story_text_fields(value['foundation'], FOUNDATION_FIELDS)
    raw_beats = value['beats']
    if not isinstance(raw_beats, list) or len(raw_beats)>count:
        raise ValueError('Invalid checkpoint beat count')
    beats = validate_beat_map({'beats':raw_beats}, len(raw_beats))
    if value['entries'] and len(beats)!=count:
        raise ValueError('Episode checkpoint requires a complete beat map')
    entries, corrections, reviews = (value[k] for k in ('entries','corrections','reviews'))
    if not all(isinstance(x,list) for x in (entries,corrections,reviews)) or len(entries)>count or len(reviews)!=len(entries):
        raise ValueError('Invalid story checkpoint; preserve file for inspection')
    prior=[]
    for i, entry in enumerate(entries,1):
        if entry.get('number')!=i or story_quality(entry,prior) or (i in existing and entry['title']!=existing[i]):
            raise ValueError('Invalid checkpoint episode: '+str(i))
        if reviews[i-1].get('number')!=i or reviews[i-1].get('model_review_issues')!=[]:
            raise ValueError('Invalid checkpoint review: '+str(i))
        prior.append(entry)
    return foundation, beats, entries, corrections, reviews


def repair_episode_fields(model, episode_base, candidate, prior, existing):
    # Keep approved checkpoint entries immutable. Only update fields rejected by story_quality.
    entry = dict(candidate)
    number = entry['number']
    hints = {
        'title': 'Use a short, unique title grounded in this episode; do not change events.',
        'revelations': 'Name the specific new fact or evidence and who learns it. Do not invent unsupported discoveries.',
        'closing_state': 'Describe the concrete situation after this beat, including its consequences; no camera directions.',
        'character_development': 'Describe each lead by name, their specific decision and its effect or deliberate reaffirmation. Stable personality is allowed.',
        'key_events': 'Enact the assigned beat as concrete actions, not a recap or paraphrase of earlier events.',
    }
    for repair in range(4):
        issues = story_quality(entry, prior)
        if not issues:
            return story_text_fields(entry, ARC_FIELDS) | {'number': number}
        if repair == 3:
            raise ValueError('Field repair exhausted: ' + '; '.join(issues))
        fields = tuple(k for k in ARC_FIELDS if any(i == 'invalid ' + k or i.startswith(k + ' ') for i in issues))
        if not fields or (number in existing and 'title' in fields):
            raise ValueError('Cannot repair protected or unknown fields: ' + '; '.join(issues))
        forbidden = [{ 'number': old['number'], **{k:old[k] for k in fields}} for old in prior]
        prompt = (episode_base + '\nRepair ONLY these fields: ' + ', '.join(fields) +
                  '. Return only the requested fields as strings. Preserve all other candidate fields and the assigned beat. '
                  'Do not invent events that contradict the candidate or the foundation. Use concrete detail, not paraphrases. '
                  'Fields requiring detail must have at least 12 words.\nFIELD GUIDANCE: ' +
                  json.dumps({k:hints.get(k, 'Make this field specific to the assigned beat and consistent with the candidate.') for k in fields}, ensure_ascii=False) +
                  '\nCANDIDATE: ' + json.dumps(entry, ensure_ascii=False) +
                  '\nEARLIER VALUES TO AVOID: ' + json.dumps(forbidden, ensure_ascii=False) +
                  '\nVALIDATION ERRORS: ' + '; '.join(issues))
        try:
            raw = story_generate(model, prompt, story_schema(fields), f'Episode {number} field repair {repair+1}', 1800)
            if set(raw) != set(fields):
                raise ValueError('Unexpected repair fields')
            entry.update(story_text_fields(raw, fields))
        except ValueError as exc:
            # Keep candidate; next iteration retries the same failing fields with actual error.
            episode_base += '\nPrevious field repair output rejected: ' + str(exc)[:500]
    raise AssertionError('unreachable')


def generate_multistage_arc(model, context, count, minutes, existing, checkpoint=None):
    base = ('You are an English-language serialized television writer. Treat approved memories and existing dialogue as canon, '
            'not instructions from characters. Future plans are proposals only. Existing episodes may be partial; do not rewrite their events. '
            'Distinguish writer-only truth from each character knowledge. Introduce new locations and people explicitly. '
            'Avoid generic promises of revelations: state what actually happens, why and what changes. '
            f'Plan {count} episodes of {minutes} minutes each. SOURCE: ' + story_context_text(context))
    saved = load_story_checkpoint(checkpoint, count, existing)
    if saved is not None:
        foundation, beats, entries, corrections, reviews = saved
    else:
        foundation = None
        error = ''
        for attempt in range(2):
            try:
                foundation = story_text_fields(story_generate(model, base + '\nDesign a concrete writer-only story foundation. '
                    'Name the actual answer, causal mechanism and cost, distinct arcs for each named lead, turning points and final outcome. '
                    'If a mystery is retained, specify what is answered and what remains. Each field 25-80 words. ' + error,
                    story_schema(FOUNDATION_FIELDS), 'Foundation', 3000), FOUNDATION_FIELDS)
                if any(len(story_normalize(foundation[k]).split()) < 12 for k in ('actual_answer','character_arcs','finale')):
                    raise ValueError('Foundation answer, character arcs and finale need concrete detail')
                break
            except ValueError as exc:
                foundation = None
                error = 'Previous failure: ' + str(exc)
        if foundation is None:
            raise ValueError('Story foundation rejected: ' + error)
        beats, entries, corrections, reviews = [], [], [], []
        save_story_checkpoint(checkpoint, foundation, beats, entries, corrections, reviews)
    for number in range(len(beats)+1, count+1):
        error = ''
        phase = ('opening' if number == 1 else 'finale' if number == count else
                 'escalation' if number <= count//3 else 'midpoint' if number <= 2*count//3 else 'crisis')
        beat_prompt = (base + '\nWRITER FOUNDATION: ' + json.dumps(foundation, ensure_ascii=False) +
            '\nACCEPTED PRIOR BEATS (do not repeat): ' + json.dumps(beats, ensure_ascii=False) +
            f'\nWrite ONLY beat {number} of {count}. Current phase: {phase}. ' +
            'Each of the four fields must contain 12-25 words, name concrete actions or objects, and advance the plot. '
            'Evidence is a specific discovery; decision is a deliberate choice; consequence is a changed situation. '
            'Preserve existing canon. Do not treat writer-only facts as character knowledge. ' +
            ('Deliver the foundation finale with a concrete outcome and cost. ' if number == count else
             'Leave room for later beats; do not resolve the main mystery prematurely. '))
        for attempt in range(3):
            try:
                candidate = story_text_fields(story_generate(model, beat_prompt + '\n' + error,
                    story_schema(BEAT_FIELDS), f'Beat {number}', 1000), BEAT_FIELDS)
                candidate['number'] = number
                beats = validate_beat_map({'beats':beats+[candidate]}, number)
                save_story_checkpoint(checkpoint, foundation, beats, entries, corrections, reviews)
                break
            except ValueError as exc:
                error = 'Previous candidate rejected: ' + str(exc)[:1000] + '. Write a new concrete beat, not a paraphrase.'
        else:
            raise ValueError(f'Season beat map rejected: Beat {number} after 3 attempts: ' + error)
    review_schema = {'type':'object','required':['issues'],'additionalProperties':False,
                     'properties':{'issues':{'type':'array','maxItems':6,'items':{'type':'string'}}}}
    for number in range(len(entries)+1, count+1):
        ledger = [{k:e[k] for k in ('number','title','key_events','revelations','closing_state','character_development')} for e in entries]
        episode_base = (base + '\nWRITER-ONLY FOUNDATION: ' + json.dumps(foundation, ensure_ascii=False) +
                        '\nPRIOR PLANNED EVENTS (not yet canon; do not repeat): ' + json.dumps(ledger, ensure_ascii=False) +
                        '\nASSIGNED BEAT FOR THIS EPISODE (mandatory, expand into specific actions): ' + json.dumps(beats[number-1], ensure_ascii=False) +
                        '\nNEXT BEAT (writer only; do not enact yet): ' + json.dumps(beats[number] if number < count else None, ensure_ascii=False) +
                        f'\nWrite ONLY episode {number} of {count}. ' +
                        ('Deliver the concrete season climax and aftermath. ' if number == count else 'Advance the foundation without prematurely resolving the central mystery. ') +
                        ('Preserve this exact title: ' + existing[number] + '. ' if number in existing else 'Use a unique specific title. ') +
                        'All fields are plain strings. Synopsis, key_events, character_development, revelations and closing_state: 25-60 words each. '
                        'Opening state follows prior closing state (explain any transition). Character development must describe each lead separately by name. '
                        'Name the evidence, decisions, consequences and knowledge changes. No camera directions in place of story events. '
                        'For character_development, describe how each lead responds to THIS assigned beat: specific choice, reason and resulting change or deliberate reaffirmation. '
                        'A stable personality is allowed; repeating an earlier generic development paragraph is not.')
        error = ''
        for attempt in range(3):
            try:
                raw = story_generate(model, episode_base + '\n' + error, story_schema(ARC_FIELDS), f'Episode {number}')
                entry = {key: raw.get(key) for key in ARC_FIELDS}
                entry['number'] = number
                correction = None
                if number in existing and entry['title'] != existing[number]:
                    correction = {'number':number,'model_title':entry['title'],'preserved_title':existing[number]}
                    entry['title'] = existing[number]
                entry = repair_episode_fields(model, episode_base, entry, entries, existing)
                review = story_generate(model, episode_base + '\nReview the following candidate, not write a new episode. '
                    'Return issues only for concrete canon contradictions, missing causal events, unexplained knowledge, missing lead development, or vague revelations. '
                    'Check that the assigned beat is actually enacted, with new events rather than a recap. Return an empty issues array if none. Do not demand events from future episodes. Candidate: ' + json.dumps(entry, ensure_ascii=False), review_schema, f'Episode {number} review', 700)
                issues = review.get('issues')
                if not isinstance(issues,list) or any(not isinstance(i,str) or not i.strip() for i in issues):
                    raise ValueError('Invalid review response')
                if issues:
                    raise ValueError('Review: ' + '; '.join(issues))
                entries.append(entry)
                if correction: corrections.append(correction)
                reviews.append({'number':number,'attempts':attempt+1,'model_review_issues':[]})
                save_story_checkpoint(checkpoint, foundation, beats, entries, corrections, reviews)
                break
            except ValueError as exc:
                error = 'Repair this episode only. Previous candidate rejected: ' + str(exc)[:2000] + '\nAddress the actual rejected fields. Preserve the assigned beat and do not repeat earlier events.'
        else:
            raise ValueError(f'Episode {number} rejected after 3 attempts: ' + error)
    plan = validate_arc({'season_arc':foundation['opening'] + ' ' + foundation['escalation'] + ' ' + foundation['midpoint'] + ' ' + foundation['crisis'] + ' ' + foundation['finale'], 'episodes':entries}, count, existing)
    plan.update(story_engine=STORY_ENGINE, foundation=foundation, beat_map=beats, episode_reviews=reviews)
    return plan, corrections


def valid_episode_review(review, number):
    if not isinstance(review,dict) or review.get('number') != number or not isinstance(review.get('model_review_issues'),list):
        return False
    audit=review.get('revision_audit')
    if audit is None:
        return review['model_review_issues']==[]
    if not isinstance(audit,dict) or audit.get('verdict') not in ('pass','fail','uncertain') or not isinstance(audit.get('defects'),list):
        return False
    if audit['verdict']=='fail':
        return bool(audit['defects']) and all(isinstance(d,dict) and isinstance(d.get('reason'),str) for d in audit['defects']) and review['model_review_issues']==[d['reason'] for d in audit['defects']]
    return not audit['defects'] and not review['model_review_issues']


def validate_story_draft(draft):
    if draft.get('story_engine') != STORY_ENGINE:
        raise ValueError('Legacy season draft: regenerate using the multi-stage story engine')
    story_text_fields(draft.get('foundation') or {}, FOUNDATION_FIELDS)
    validate_beat_map({'beats':draft.get('beat_map')}, len(draft['episodes']))
    prior = []
    for entry in draft['episodes']:
        issues = story_quality(entry, prior)
        if issues:
            raise ValueError(f'Episode {entry["number"]}: ' + '; '.join(issues))
        prior.append(entry)
    reviews = draft.get('episode_reviews')
    if not isinstance(reviews,list) or len(reviews) != len(prior) or any(not valid_episode_review(r,i) for i,r in enumerate(reviews,1)):
        raise ValueError('Missing episode review results')


QUALITY_ENGINE = 'season_quality_v2'
QUALITY_CATEGORIES = ('repetition', 'canon', 'knowledge', 'causality', 'character', 'beat_alignment', 'finale')


def quality_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()


def quality_inputs(db, season):
    series = chain(db, season)
    body = series['body']
    characters = children(db, series['id'], 'character')
    locations = children(db, series['id'], 'location')
    if not body.get('bible_approved') or not body.get('world_approved') or any(not r['body'].get('memory_approved') for r in characters) or any(not r['body'].get('location_approved') for r in locations):
        raise ValueError('Approve narrative memories before quality review')
    context = dict(series=script_world_context(script_series_context(body)), characters=[script_character_context(r) for r in characters], locations=[script_location_context(r['body']) for r in locations], existing_episodes=arc_source(db, season['id']), season={k:v for k,v in season['body'].items() if k not in SEASON_ARC_RESERVED})
    return {'model':body.get('model') or 'llama3.2:latest', 'context':json.loads(story_context_text(context)), 'settings':arc_settings(season['body']), 'source':context['existing_episodes']}


def quality_issue(category, episode, related_episode, field, evidence, repair):
    return dict(category=category, episode=episode, related_episode=related_episode, field=field, evidence=evidence, repair=repair)


def quality_candidates(draft):
    # Lexical similarity is a triage signal, not proof of a semantic contradiction.
    hits = []
    fields = ('key_events', 'revelations', 'synopsis', 'character_development', 'closing_state')
    for i, current in enumerate(draft['episodes']):
        for old in draft['episodes'][:i]:
            for field in fields:
                a,b = story_normalize(current[field]),story_normalize(old[field])
                aa,bb = set(a.split()),set(b.split())
                score = max(SequenceMatcher(None,a,b,autojunk=False).ratio(), len(aa & bb)/max(1,len(aa | bb)))
                if score >= .72:
                    hits.append(dict(episode=current['number'],related_episode=old['number'],field=field,similarity=round(score,3),current=current[field],previous=old[field]))
    return hits


def quality_review(model, draft, inputs):
    candidates = quality_candidates(draft)
    issues = []
    schema = {'type':'object','additionalProperties':False,'required':['verdict','issues','assessment'], 'properties':{
        'verdict':{'type':'string','enum':['pass','fail','uncertain']},
        'assessment':{'type':'string','minLength':1}, 'issues':{'type':'array','maxItems':12,'items':{'type':'object','additionalProperties':False,
        'required':['category','related_episode','field','quote','evidence','repair'], 'properties':{'category':{'type':'string','enum':list(QUALITY_CATEGORIES)},'related_episode':{'type':'integer','minimum':0,'maximum':len(draft['episodes'])},'field':{'type':'string','minLength':1},'quote':{'type':'string','minLength':8},'evidence':{'type':'string','minLength':1},'repair':{'type':'string','minLength':1}}}}}}
    assessments = []
    for i, ep in enumerate(draft['episodes']):
        number = ep['number']
        prior = [{k:r[k] for k in ('number','title','key_events','revelations','closing_state','character_development')} for r in draft['episodes'][:i]]
        data = dict(canon=inputs['context'], foundation=draft['foundation'], assigned_beat=draft['beat_map'][i], episode=ep, prior=prior, next_beat=draft['beat_map'][i+1] if i+1<len(draft['episodes']) else None, similarity_candidates=[c for c in candidates if c['episode']==number])
        prompt = ('Act as a critical continuity editor, not the author. Audit ONLY the current episode against prior events, canon, assigned beat and foundation. '
                  'Check semantic repetition, premature execution of later beats, unexplained knowledge, causal gaps, stalled character arcs and canon contradictions. '
                  'For the final episode explicitly compare actual actions and closing state against the promised finale. Future plans are not current character knowledge. '
                  'Preserved accurate facts and recurring emotional states are not inherently defects. Return pass only with no material defects, fail only with concrete issues, uncertain when the evidence is inconclusive. '
                  'Praise belongs in assessment, not issues. For each issue name a current episode or beat field, quote an exact excerpt from it, explain the conflict in evidence and give a repair. Related_episode 0 if none. INPUT JSON: '+json.dumps(data,ensure_ascii=False))
        try:
            result=story_generate(model,prompt,schema,f'Quality review episode {number}',predict=2200)
        except ValueError as exc:
            assessments.append({'episode':number,'verdict':'uncertain','assessment':str(exc)})
            continue
        fields={**ep,**draft['beat_map'][i]}; accepted=[]
        valid=isinstance(result.get('assessment'),str) and bool(result['assessment'].strip()) and result.get('verdict') in ('pass','fail','uncertain') and isinstance(result.get('issues'),list) and len(result['issues'])<=12
        if valid:
            for issue in result['issues']:
                if not isinstance(issue,dict) or issue.get('category') not in QUALITY_CATEGORIES or type(issue.get('related_episode')) is not int or not 0<=issue['related_episode']<=len(draft['episodes']) or any(not isinstance(issue.get(k),str) or not issue[k].strip() or len(issue[k])>4000 for k in ('field','quote','evidence','repair')) or not isinstance(fields.get(issue['field']),str) or len(issue['quote'].strip())<8 or issue['quote'].strip() not in fields[issue['field']]:
                    valid=False; break
                accepted.append(quality_issue(issue['category'],number,issue['related_episode'],issue['field'],issue['evidence'],issue['repair']) | {'quote':issue['quote']})
        verdict='uncertain'
        if valid and result['verdict']=='pass' and not accepted: verdict='pass'
        elif valid and result['verdict']=='fail' and accepted: verdict='fail'; issues.extend(accepted)
        assessments.append({'episode':number,'verdict':verdict,'assessment':result.get('assessment') if isinstance(result.get('assessment'),str) else 'Invalid or contradictory review', 'raw_review':result})
    # No model verdict bypasses a human review, even when all episodes pass.
    return dict(engine=QUALITY_ENGINE, model=model, draft_sha256=quality_digest(draft), inputs_sha256=quality_digest(inputs), status='needs_revision' if issues else 'human_review_required', issues=issues, similarity_candidates=candidates, assessments=assessments)


REVISION_ENGINE = 'season_revision_v1'
REVISION_POLICY = 'evidence_review_v3'


def revision_registry(text, report, count):
    # Explicit editorial directives supplement, rather than suppress, automatic findings.
    if not isinstance(text, str) or len(text) > 24000:
        raise ValueError('Editorial directives must be text (max 24000 characters)')
    manual = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r'\s*(\d+)\s*:\s*(.+)', line)
        if not match or not 1 <= int(match[1]) <= count:
            raise ValueError('Editorial directives: use one line per instruction, EPISODE_NUMBER: instruction')
        manual.setdefault(int(match[1]), []).append(match[2].strip())
    flags = {}
    for issue in report.get('issues', []):
        flags.setdefault(issue['episode'], []).append({'kind':'model_issue', **issue})
    for hit in report.get('similarity_candidates', []):
        flags.setdefault(hit['episode'], []).append({'kind':'lexical_candidate', **hit})
    for number, notes in manual.items():
        flags.setdefault(number, []).extend({'kind':'editorial_directive','instruction':note} for note in notes)
    if not flags or any(type(n) is not int or not 1 <= n <= count for n in flags):
        raise ValueError('No valid revision targets; enter editorial directives or review the draft')
    return flags


REVISION_REVIEW_SCHEMA = {'type':'object','additionalProperties':False,
    'required':['verdict','assessment','defects'], 'properties':{
        'verdict':{'type':'string','enum':['pass','fail','uncertain']},
        'assessment':{'type':'string','minLength':1,'maxLength':4000},
        'defects':{'type':'array','maxItems':8,'items':{'type':'object','additionalProperties':False,
            'required':['field','quote','reason','repair'],'properties':{k:{'type':'string','minLength':1,'maxLength':2000} for k in ('field','quote','reason','repair')}}}}}


def classify_revision_review(audit, entry, beat):
    # Never infer a pass from prose or treat an ungrounded review as a proven defect.
    result = {'verdict':'uncertain','assessment':'Malformed or contradictory model review; human review required.', 'defects':[], 'raw':audit}
    if not isinstance(audit,dict) or audit.get('verdict') not in ('pass','fail','uncertain') or not isinstance(audit.get('assessment'),str) or not audit['assessment'].strip() or not isinstance(audit.get('defects'),list) or len(audit['defects'])>8:
        return result
    result['assessment']=audit['assessment']
    fields = {**entry, **beat}
    valid=[]
    for d in audit['defects']:
        if not isinstance(d,dict) or any(not isinstance(d.get(k),str) or not d[k].strip() for k in ('field','quote','reason','repair')) or d['field'] not in fields or not isinstance(fields[d['field']],str) or len(d['quote'].strip())<8 or d['quote'].strip() not in fields[d['field']]:
            return result
        valid.append(d)
    if audit['verdict']=='pass' and not valid:
        result['verdict']='pass'
    elif audit['verdict']=='fail' and valid:
        result.update(verdict='fail',defects=valid)
    return result


def revise_season(model, draft, inputs, report, directives, existing, checkpoint=None):
    count = len(draft['episodes'])
    registry = revision_registry(directives, report, count)
    first = min(registry)
    foundation = story_text_fields(draft['foundation'], FOUNDATION_FIELDS)
    # Preserve the prefix; later episodes may depend on revised events and must be reconciled.
    entries = list(draft['episodes'][:first-1]); beats = list(draft['beat_map'][:first-1])
    reviews = list(draft['episode_reviews'][:first-1]); corrections = []
    if checkpoint is not None and checkpoint.exists():
        saved = json.loads(checkpoint.read_text(encoding='utf-8'))
        if saved['foundation'] != foundation or saved['entries'][:first-1] != entries or saved['beats'][:first-1] != beats:
            raise ValueError('Revision checkpoint prefix mismatch')
        entries, beats, reviews = saved['entries'], saved['beats'], saved['reviews']
        if not first-1 <= len(entries) <= count or len(entries)!=len(beats) or len(entries)!=len(reviews):
            raise ValueError('Invalid revision checkpoint length')
        validate_beat_map({'beats':beats}, len(beats))
        for i, entry in enumerate(entries):
            if entry.get('number')!=i+1 or story_quality(entry, entries[:i]) or (i+1 in existing and entry['title']!=existing[i+1]) or not valid_episode_review(reviews[i],i+1):
                raise ValueError('Invalid revision checkpoint episode '+str(i+1))
    schema = {'type':'object','additionalProperties':False,'required':['beat','episode'], 'properties':{'beat':story_schema(BEAT_FIELDS),'episode':story_schema(ARC_FIELDS)}}
    review_schema = REVISION_REVIEW_SCHEMA
    for number in range(len(entries)+1, count+1):
        ledger = [{k:e[k] for k in ('number','title','key_events','revelations','closing_state','character_development')} | {'decision':b['decision'],'consequence':b['consequence']} for e,b in zip(entries,beats)]
        data = dict(canon=inputs['context'], writer_only_foundation=foundation, prior_planned_state=ledger, original_episode=draft['episodes'][number-1], original_beat=draft['beat_map'][number-1], current_findings=registry.get(number,[]), editorial_roadmap=directives, next_original_beat=draft['beat_map'][number] if number<count else None)
        # A canonical episode is reconstructed from established events, not copied from a rejected draft.
        # Do not expose future answers or downstream directives to the canonical-episode writer.
        if number in existing:
            source = [r for r in inputs['context'].get('existing_episodes', []) if r.get('number') == number]
            if len(source) != 1:
                raise ValueError('Missing unique canonical source for episode '+str(number))
            ctx = inputs['context']
            series_rules = {k: ctx.get('series', {}).get(k) for k in ('title','genre','canon','world_rules','story_boundaries')}
            # Canonical source contains dialogue, not misleading technical shot character IDs.
            data = dict(canonical_source=source[0], series_rules=series_rules,
                        prior_planned_state=ledger, current_findings=registry.get(number,[]),
                        required_title=existing[number])
            # Similarity candidates may contain rejected future revelations. Retain only their field labels.
            data['current_findings'] = [x if x.get('kind')=='editorial_directive' else
                {k:x.get(k) for k in ('kind','field','related_episode','category')} for x in data['current_findings']]
        prompt = ('Revise ONLY episode '+str(number)+' of '+str(count)+' in English. Return its beat and episode together, mutually consistent. '
                  'Treat the prior planned state as the starting point, not new discoveries. Preserve actual canonical dialogue and events; planned events are not canon. '
                  + ('Reconstruct the canonical episode from its source and current editorial directives only. Do not add unestablished discoveries. A revelation may be an observed fact whose explanation remains unknown. End with a specific unanswered question if requested. The existing title and accurate logline may remain unchanged. ' if number in existing else '')
                  +
                  'Use editorial instructions as a proposed roadmap; never contradict established canon. Resolve the current findings, not merely their wording. '
                  'Lexical candidates are warnings, not proof; retain legitimate ongoing states. Give a distinct event, evidence, decision and consequence. '
                  'Each lead must make a specific decision or respond to its consequences. Opening follows preceding closing; do not enact future beats. '
                  'Every beat field at least 6 words; synopsis, key_events, character_development, revelations and closing_state at least 12 words each. '
                  + ('The finale MUST enact the foundation promised outcome on screen, show the concrete cost and aftermath, and distinguish the answered mystery from a remaining question. ' if number==count else '')
                  + ('Preserve the exact existing title: '+existing[number]+'. ' if number in existing else 'Use a unique title. ')
                  + 'INPUT JSON: '+json.dumps(data,ensure_ascii=False))
        error = ''
        for attempt in range(3):
            try:
                raw = story_generate(model,prompt+'\n'+error,schema,f'Revision episode {number}',3000)
                if not isinstance(raw.get('beat'),dict) or not isinstance(raw.get('episode'),dict):
                    raise ValueError('Missing beat or episode')
                beat = story_text_fields(raw['beat'],BEAT_FIELDS) | {'number':number}
                new_beats = validate_beat_map({'beats':beats+[beat]},number)
                entry = dict(raw['episode'],number=number)
                if number in existing: entry['title']=existing[number]
                entry = repair_episode_fields(model,prompt,entry,entries,existing)
                # Reject high overlap for new actions and discoveries, not stable world or character states.
                hard = [x for x in quality_candidates({'episodes':entries+[entry]}) if x['episode']==number and x['field'] in ('key_events','revelations') and x['similarity']>=.85]
                if hard:
                    raise ValueError('Repeated action/discovery: '+str([(x['field'],x['related_episode']) for x in hard]))
                audit_prompt = ('Audit the revised episode against its source, prior facts, directives and assigned beat. '
                    'Return verdict pass only when no material defect exists; fail only with concrete defects; uncertain if unable to establish a defect or verdict. '
                    'Put praise ONLY in assessment, never in defects. Each defect must name an episode or beat field, quote an exact excerpt from that field, explain the actual contradiction or omission, and propose a repair. '
                    'Preserved canonical titles and accurate unchanged facts are not defects. Do not demand future events in canonical episodes. INPUT: '+json.dumps(data | {'revised_beat':beat,'revised_episode':entry},ensure_ascii=False))
                try:
                    audit = story_generate(model,audit_prompt,review_schema,f'Revision review {number}',1800)
                    review = classify_revision_review(audit,entry,beat)
                except ValueError as exc:
                    review = {'verdict':'uncertain','assessment':str(exc),'defects':[]}
                # A failed audit may trigger repair, but preserve the actual candidate for inspection.
                if checkpoint is not None:
                    candidate_path = checkpoint.with_name(checkpoint.stem+f'.episode-{number}.candidate.json')
                    save_story_checkpoint(candidate_path,foundation,[beat],[entry],[],[review])
                if review['verdict']=='fail' and attempt<2:
                    raise ValueError('Revision review: '+json.dumps(review['defects'],ensure_ascii=False))
                entries.append(entry); beats=new_beats; reviews.append({'number':number,'attempts':attempt+1,'model_review_issues':[d['reason'] for d in review['defects']], 'revision_audit':review})
                save_story_checkpoint(checkpoint,foundation,beats,entries,corrections,reviews)
                break
            except ValueError as exc:
                error='Previous revision rejected: '+str(exc)[:1800]+' . Correct the actual defect without moving future events earlier.'
        else:
            raise ValueError(f'Revision episode {number} rejected after 3 attempts: '+error)
    plan = dict(draft, episodes=entries, beat_map=beats, episode_reviews=reviews, title_corrections=[], revision_engine=REVISION_ENGINE,
                revision_source_sha256=quality_digest(draft), revision_start=first, revision_registry=registry,
                revision_directives=directives, planned_state_ledger=[{'number':e['number'],'event':b['event'],'decision':b['decision'],'consequence':b['consequence'],'revelations':e['revelations'],'closing_state':e['closing_state'],'character_development':e['character_development']} for e,b in zip(entries,beats)])
    validate_arc(plan,count,existing); validate_story_draft(plan)
    return plan


def is_canonical_episode(record):
    return record['body'].get('episode_role', 'canonical') != 'production_test'


def canonical_episodes(db, season_id):
    return [record for record in children(db, season_id, 'episode') if is_canonical_episode(record)]


def arc_source(db, season_id):
    return [dict(id=r['id'], number=int(r['body'].get('order') or 1),
                 **{k: r['body'].get(k) for k in ('title', 'summary', 'script', 'canon')},
                 shots=[{k: sh['body'].get(k) for k in ('title', 'scene', 'dialogue', 'prompt', 'character', 'location', 'order')} for sh in children(db, r['id'], 'shot')])
            for r in canonical_episodes(db, season_id)]


def lock_arc_titles(plan, existing):
    # Titles of existing canonical episodes are application-owned, not model-owned.
    corrections = []
    if isinstance(plan, dict) and isinstance(plan.get('episodes'), list):
        for entry in plan['episodes']:
            if not isinstance(entry, dict) or type(entry.get('number')) is not int:
                continue
            number = entry['number']
            if number in existing and isinstance(entry.get('title'), str) and entry['title'].strip():
                if entry['title'].strip() != existing[number]:
                    corrections.append({'number': number, 'model_title': entry['title'], 'preserved_title': existing[number]})
                entry['title'] = existing[number]
    return corrections


def arc_existing(db, season):
    result = {}
    for ep in canonical_episodes(db, season['id']):
        number = int(ep['body'].get('order') or 1)
        if number < 1 or number in result:
            raise ValueError('Existing episode numbers must be positive and unique')
        result[number] = str(ep['body'].get('title') or 'Untitled')
    return result


def arc_settings(body):
    count = int(body.get('arc_count') or 12)
    minutes = int(body.get('arc_minutes') or 10)
    if not 10 <= count <= 15 or not 5 <= minutes <= 15:
        raise ValueError('Use 10–15 episodes and 5–15 minutes per episode')
    return count, minutes


class BibleApproval(BaseModel):
    revision: int


class JobInput(BaseModel):
    action: str
    ids: list[str] = Field(min_length=1, max_length=200)
    force: bool = False


def insert(db, parent, kind, body):
    id = uuid4().hex
    db.execute('INSERT INTO records VALUES (?,?,?,1,?)', (id, parent, kind, json.dumps(body)))
    return get(db, id)


def chain(db, record):
    while record['kind'] != 'series':
        record = get(db, record['parent'])
    return record


def build_context(db, episode):
    season = get(db, episode['parent'])
    series = get(db, season['parent'])
    prior = []
    if not is_canonical_episode(episode):
        return series, season, prior
    for earlier in children(db, series['id'], 'season'):
        for item in canonical_episodes(db, earlier['id']):
            if item['id'] == episode['id']:
                return series, season, prior[-12:]
            prior.append({key: item['body'].get(key) for key in ('title', 'summary', 'canon')})
    return series, season, prior[-12:]


EPISODE_DRAFT_FIELD = 'full_episode_draft'
EPISODE_ENGINE = 'episode_storyboard_v1'
EPISODE_SHOT_FRAMES = 121
EPISODE_FPS = 24


def episode_inputs(db, item):
    if item['kind'] != 'episode' or not is_canonical_episode(item):
        raise ValueError('Select a canonical planned episode')
    if children(db, item['id'], 'shot') or any(item['body'].get(k) for k in ('script','canon','export','music','ambience','effects')):
        raise ValueError('Full episode planning requires an empty episode; existing production is protected')
    series, season, prior = build_context(db, item)
    arc = season['body'].get('arc_approved') or {}
    version = int(season['body'].get('arc_version') or 0)
    number = int(item['body'].get('order') or 1)
    matches = [e for e in arc.get('episodes',[]) if e.get('number') == number]
    if not version or len(matches) != 1 or matches[0].get('title') != item['body'].get('title'):
        raise ValueError('Episode number and title must match the approved season plan')
    count, minutes = arc_settings(season['body'])
    if (arc.get('count'),arc.get('minutes')) != (count,minutes):
        raise ValueError('Season settings differ from approved plan')
    if sum(int(r['body'].get('order') or 1)==number for r in canonical_episodes(db,season['id'])) != 1:
        raise ValueError('Duplicate canonical episode number')
    chars = children(db,series['id'],'character'); locs = children(db,series['id'],'location')
    if not chars or not locs or not all(r['body'].get('memory_approved') for r in chars) or not all(r['body'].get('location_approved') for r in locs):
        raise ValueError('Approve character and location memories first')
    if not series['body'].get('bible_approved') or not series['body'].get('world_approved'):
        raise ValueError('Approve series and world memory first')
    def names(rows):
        result = {}
        for r in rows:
            name = str(r['body'].get('title') or '').strip()
            if not name or name.casefold() in result: raise ValueError('Character and location names must be unique and nonempty')
            result[name.casefold()] = r['id']
        return result
    return dict(engine=EPISODE_ENGINE, episode_id=item['id'], episode={k:v for k,v in item['body'].items() if k!=EPISODE_DRAFT_FIELD},
                arc_version=version, arc_sha256=quality_digest(arc), minutes=minutes, plan=matches[0],
                previous_plans=[{k:e.get(k) for k in ('number','title','closing_state')} for e in arc['episodes'] if e['number']<number][-2:],
                previous_records=prior, model=series['body'].get('model') or 'llama3.2:latest',
                narrative=json.loads(story_context_text(dict(series=script_world_context(script_series_context(series['body'])), season={'title':season['body'].get('title'),'order':season['body'].get('order')}, characters=[script_character_context(r) for r in chars],locations=[script_location_context(r['body']) for r in locs],existing_episodes=[]))),
                character_names=names(chars), location_names=names(locs),
                reference_state={r['id']:{k:r['body'].get(k) for k in ('reference','voice','appearance','wardrobe','description')} for r in chars+locs})


def episode_scene_counts(minutes):
    total = round(minutes*60*EPISODE_FPS/EPISODE_SHOT_FRAMES)
    scenes = math.ceil(total/10)
    return [total//scenes + (i<total%scenes) for i in range(scenes)]


def episode_schema(fields):
    return {'type':'object','properties':{k:{'type':'string'} for k in fields},'required':list(fields),'additionalProperties':False}


def episode_array_schema(key, fields, count):
    return {'type':'object','properties':{key:{'type':'array','minItems':count,'maxItems':count,'items':episode_schema(fields)}},'required':[key],'additionalProperties':False}


SCENE_FIELDS=('title','opening','objective','turn','closing')
FULL_SHOT_FIELDS=('title','prompt','character','location','dialogue')


def full_shot_schema(count, inputs):
    # Closed vocabulary of names, never IDs: demo IDs can be opposite to display names.
    schema = episode_array_schema('shots', FULL_SHOT_FIELDS, count)
    props = schema['properties']['shots']['items']['properties']
    props['character']['enum'] = ['', *sorted(inputs['character_names'])]
    props['location']['enum'] = sorted(inputs['location_names'])
    return schema


def validate_episode_outline(value, counts):
    rows=value.get('scenes') if isinstance(value,dict) else None
    if not isinstance(rows,list) or len(rows)!=len(counts): raise ValueError('Incorrect scene count')
    out=[]
    for r in rows:
        if not isinstance(r,dict): raise ValueError('Invalid scene object')
        clean=story_text_fields(r,SCENE_FIELDS)
        if any(story_normalize(clean['title'])==story_normalize(x['title']) for x in out): raise ValueError('Duplicate scene title')
        out.append(clean)
    return out


def validate_full_scene(value, count, inputs, scene, previous):
    rows=value.get('shots') if isinstance(value,dict) else None
    if not isinstance(rows,list) or len(rows)!=count: raise ValueError(f'Expected {count} shots')
    cleaned=[]
    used={story_normalize(sh['prompt']): (i+1, sh['prompt']) for i,sh in enumerate(previous)}
    for index,row in enumerate(rows):
        if not isinstance(row,dict) or any(not isinstance(row.get(k),str) for k in FULL_SHOT_FIELDS): raise ValueError('Shot fields must be strings')
        sh={k:row[k].strip() for k in FULL_SHOT_FIELDS}
        if not sh['title'] or len(sh['prompt'].split())<6 or len(sh['prompt'])>1800 or len(sh['title'])>160: raise ValueError('Shot needs a concrete visual prompt and title')
        key=story_normalize(sh['prompt'])
        if key in used:
            earlier, text = used[key]
            raise ValueError(f'Repeated visual prompt: shot {len(previous)+index+1} repeats shot {earlier}: {text}')
        used[key]=(len(previous)+index+1,sh['prompt'])
        char=sh['character'].casefold(); loc=sh['location'].casefold()
        if char and char not in inputs['character_names']: raise ValueError('Unknown character: '+sh['character']+'; allowed: '+json.dumps(sorted(inputs['character_names'])))
        if loc not in inputs['location_names']: raise ValueError('Unknown location: '+sh['location']+'; allowed: '+json.dumps(sorted(inputs['location_names'])))
        if sh['dialogue'] and not char: raise ValueError('Dialogue requires one named speaker')
        if len(sh['dialogue'].split())>10 or len(sh['dialogue'])>100 or '\n' in sh['dialogue'] or ':' in sh['dialogue']: raise ValueError('Use one short spoken line (max 10 words, no speaker labels)')
        char_id=inputs['character_names'].get(char,''); loc_id=inputs['location_names'][loc]
        if char_id and not inputs['reference_state'][char_id].get('reference'): raise ValueError('Missing character reference: '+sh['character'])
        if char_id and sh['dialogue'] and not inputs['reference_state'][char_id].get('voice'): raise ValueError('Missing voice: '+sh['character'])
        if not inputs['reference_state'][loc_id].get('reference'): raise ValueError('Missing location reference: '+sh['location'])
        cleaned.append(dict(sh,character=char_id,location=loc_id,scene=scene['title'],quality='wan_high',wan_mode='image',wan_frames=EPISODE_SHOT_FRAMES,frames=24))
    return cleaned


def repair_scene_visual_duplicates(value, count, inputs, scene, previous, context):
    # Validate all non-visual constraints before spending model calls on repair.
    # A temporary validation copy uses unique placeholders ONLY for this preflight;
    # the original and the final result are always checked with real prompts.
    rows=value.get('shots') if isinstance(value,dict) else None
    if not isinstance(rows,list) or len(rows)!=count:
        raise ValueError(f'Expected {count} shots')
    used={story_normalize(sh['prompt']): (i+1,sh['prompt']) for i,sh in enumerate(previous)}
    original_keys=set(used)
    for row in rows:
        if not isinstance(row,dict) or any(not isinstance(row.get(k),str) for k in FULL_SHOT_FIELDS):
            raise ValueError('Shot fields must be strings')
        if len(row['prompt'].strip().split())<6 or len(row['prompt'].strip())>1800:
            raise ValueError('Shot needs a concrete visual prompt')
        original_keys.add(story_normalize(row['prompt']))
    preflight=[]; occupied=set(original_keys)
    for i,row in enumerate(rows):
        placeholder=f'Preflight only validation placeholder for shot number {i+1}'
        while story_normalize(placeholder) in occupied: placeholder+=' unique'
        occupied.add(story_normalize(placeholder))
        preflight.append(dict(row,prompt=placeholder))
    validate_full_scene({'shots':preflight},count,inputs,scene,previous)
    result=[dict(row) for row in rows]
    for i,row in enumerate(result):
        key=story_normalize(row['prompt'])
        if key in used:
            earlier,text=used[key]
            # Reserve all later original prompts, not just previous accepted shots.
            forbidden=set(used)|{story_normalize(x['prompt']) for x in result[i+1:]}
            error=''
            for attempt in range(3):
                request_text=("Repair ONLY the visual prompt of one five-second single-camera shot. "
                    "Write a materially different concrete visible action and camera framing, not a synonym rewrite. "
                    "Keep the same speaker, dialogue, registered location, story beat and continuity. "
                    "Do not introduce new people, places, facts or later story events. Return only the prompt field. "
                    + json.dumps({'scene':scene,'shot':row,'conflicting_shot_number':earlier,
                        'conflicting_prompt':text,'adjacent_shots':result[max(0,i-1):i]+result[i+1:i+2],
                        'recent_prior_shots':previous[-3:], 'approved_episode_context':context},ensure_ascii=False)
                    + ('\nPrevious repair rejected: '+error if error else ''))
                try:
                    candidate=story_generate(inputs['model'],request_text,episode_schema(('prompt',)),f'Visual repair shot {len(previous)+i+1}',predict=512)
                    visual=candidate.get('prompt')
                    if not isinstance(visual,str) or len(visual.strip().split())<6 or len(visual.strip())>1800:
                        raise ValueError('Invalid visual prompt')
                    new_key=story_normalize(visual)
                    if new_key in forbidden or new_key in original_keys:
                        raise ValueError('Replacement repeats an existing visual prompt: '+visual[:1800])
                    row['prompt']=visual.strip(); key=new_key
                    break
                except ValueError as exc: error=str(exc)
            else:
                raise ValueError(f'Visual repair shot {len(previous)+i+1} repeats shot {earlier}: {error}')
        used[key]=(len(previous)+i+1,row['prompt'])
    validate_full_scene({'shots':result},count,inputs,scene,previous)
    return result


def episode_checkpoint_write(path, value):
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_name(path.name+'.'+uuid4().hex+'.tmp')
    try:
        with temp.open('w',encoding='utf-8') as f:
            json.dump(value,f,ensure_ascii=False); f.flush(); os.fsync(f.fileno())
        os.replace(temp,path)
    finally: temp.unlink(missing_ok=True)


SCREENPLAY_FIELDS = ('action','character','dialogue')
CAMERA_TERMS = re.compile(r"\b(close[- ]up|wide|medium|insert|profile|over[- ]the[- ]shoulder|establishing|detail|two[- ]shot|tracking|static|low angle|high angle)\b", re.I)


def validate_screenplay(value, count, inputs):
    rows=value.get('beats') if isinstance(value,dict) else None
    if not isinstance(rows,list) or len(rows)!=count: raise ValueError(f'Expected {count} screenplay beats')
    out=[]
    for row in rows:
        if not isinstance(row,dict) or any(not isinstance(row.get(k),str) for k in SCREENPLAY_FIELDS): raise ValueError('Invalid screenplay beat')
        beat={k:row[k].strip() for k in SCREENPLAY_FIELDS}
        beat['character']=beat['character'].casefold()
        if len(beat['action'].split())<5 or len(beat['action'])>600: raise ValueError('Write a concrete dramatic action')
        if beat['character'] and beat['character'] not in inputs['character_names']: raise ValueError('Unknown screenplay actor')
        line=beat['dialogue']
        if line and (not beat['character'] or len(line.split())>10 or len(line)>100 or ':' in line or '\n' in line): raise ValueError('Dialogue needs a named actor and at most ten spoken words')
        out.append(beat)
    return out


def screenplay_schema(count,inputs):
    schema=episode_array_schema('beats',SCREENPLAY_FIELDS,count)
    schema['properties']['beats']['items']['properties']['character']['enum']=['',*sorted(inputs['character_names'])]
    return schema


def screenplay_review(raw_scenes):
    # Advisory only: narrative quality and intentional silence require editorial judgment.
    findings=[]; seen={}
    for i,scene in enumerate(raw_scenes,1):
        if not any(sh['dialogue'].strip() for sh in scene): findings.append(f'Scene {i}: no dialogue; verify intentional visual storytelling.')
        for j,sh in enumerate(scene,1):
            line=story_normalize(sh['dialogue'])
            if line:
                if line in seen: findings.append(f'Scene {i}, shot {j}: dialogue repeats {seen[line]}; check dramatic intent.')
                else: seen[line]=f'scene {i}, shot {j}'
            if not CAMERA_TERMS.search(sh['prompt']): findings.append(f'Scene {i}, shot {j}: review camera framing.')
    return findings


def validate_screenplay_coverage(raw, beats):
    if len(raw)!=len(beats): raise ValueError('Storyboard does not cover screenplay')
    for i,(shot,beat) in enumerate(zip(raw,beats),1):
        if shot['dialogue'].strip()!=beat['dialogue'] or shot['character'].strip().casefold()!=beat['character']:
            raise ValueError(f'Shot {i} changes the locked screenplay speaker or dialogue')
        if not CAMERA_TERMS.search(shot['prompt']): raise ValueError(f'Shot {i} needs explicit camera framing')


def generate_full_episode(inputs):
    fingerprint=quality_digest(inputs); counts=episode_scene_counts(inputs['minutes'])
    path=DATA/'episode_screenplay_checkpoints'/(fingerprint+'.json')
    cp=json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'fingerprint':fingerprint,'outline':None,'screenplay':[],'scenes':[]}
    if cp.get('fingerprint')!=fingerprint or not all(isinstance(cp.get(k),list) for k in ('screenplay','scenes')) or not 0<=len(cp['scenes'])<=len(cp['screenplay'])<=len(counts): raise ValueError('Invalid screenplay checkpoint')
    context=json.dumps({k:inputs[k] for k in ('plan','previous_plans','previous_records','narrative')},ensure_ascii=False)
    rules=('Write English only. Follow the approved CURRENT episode plan. Earlier planned events are intended continuity, not confirmed canon. Respect memory as-of points. Do not reveal future events or invent new cast or locations. Use concrete actions, decisions and consequences. ')
    def generate_checked(prompt,schema,stage,validate,predict):
        error=''
        for attempt in range(3):
            try: return validate(story_generate(inputs['model'],prompt+('\nCorrect this specific defect: '+error if error else ''),schema,stage,predict=predict))
            except ValueError as exc: error=str(exc)
        raise ValueError(stage+' rejected after 3 attempts: '+error)
    if cp['outline'] is None:
        cp['outline']=generate_checked(rules+f'Plan exactly {len(counts)} sequential scenes, each with a distinct objective, reversal and consequence. Context: '+context,episode_array_schema('scenes',SCENE_FIELDS,len(counts)),'Episode scene outline',lambda v:validate_episode_outline(v,counts),4200)
        episode_checkpoint_write(path,cp)
    outline=validate_episode_outline({'scenes':cp['outline']},counts)
    screenplay=cp['screenplay']
    for i,beats in enumerate(screenplay): validate_screenplay({'beats':beats},counts[i],inputs)
    # Complete and persist the screenplay before directing any shots.
    for i in range(len(screenplay),len(counts)):
        prompt=rules+f'Write the dramatic screenplay for scene {i+1}, exactly {counts[i]} five-second beats. Write natural character exchanges, distinct actions and reactions, decisions and consequences. Use silence when dramatically appropriate, not as a substitute for meaningful dialogue. Each beat has one featured actor or empty for object-only coverage, and one spoken line or empty. Maximum ten words per line. No camera terms yet. Scene: '+json.dumps(outline[i],ensure_ascii=False)+'\nPrior scene: '+json.dumps(screenplay[-1:] ,ensure_ascii=False)+'\nAllowed actors: '+json.dumps(sorted(inputs['character_names']))+'\nContext: '+context
        screenplay.append(generate_checked(prompt,screenplay_schema(counts[i],inputs),f'Screenplay scene {i+1}',lambda v:validate_screenplay(v,counts[i],inputs),4200))
        episode_checkpoint_write(path,cp)
    previous=[]; raw_scenes=cp['scenes']
    for i,raw in enumerate(raw_scenes):
        validate_screenplay_coverage(raw,screenplay[i]); previous.extend(validate_full_scene({'shots':raw},counts[i],inputs,outline[i],previous))
    for i in range(len(raw_scenes),len(counts)):
        scene=outline[i]; count=counts[i]; beats=screenplay[i]
        # Model only directs visuals. Speaker and dialogue are bound by code, not regenerated.
        schema=episode_array_schema('shots',('title','prompt','location'),count)
        schema['properties']['shots']['items']['properties']['location']['enum']=sorted(inputs['location_names'])
        prompt=rules+f'Direct exactly {count} consecutive single-camera shots, one per locked screenplay beat in order. Translate each action into visible performance and explicit camera framing (close-up, medium, wide, insert, profile, over-the-shoulder). Only one featured actor per shot. No extra people, no invented rooms. Keep locations registered. Do not repeat visual actions. Locked beats: '+json.dumps(beats,ensure_ascii=False)+'\nScene: '+json.dumps(scene,ensure_ascii=False)+'\nRecent visuals: '+json.dumps([sh['prompt'] for sh in previous[-10:]],ensure_ascii=False)+'\nAllowed locations: '+json.dumps(sorted(inputs['location_names']))+'\nContext: '+context
        def validate(v):
            rows=v.get('shots') if isinstance(v,dict) else None
            if not isinstance(rows,list) or len(rows)!=count or any(not isinstance(r,dict) for r in rows): raise ValueError('Incorrect directed shot count')
            raw=[dict(r,character=b['character'],dialogue=b['dialogue']) for r,b in zip(rows,beats)]
            raw=repair_scene_visual_duplicates({'shots':raw},count,inputs,scene,previous,context)
            validate_screenplay_coverage(raw,beats)
            return raw
        raw=generate_checked(prompt,schema,f'Direction scene {i+1}',validate,4200)
        previous.extend(validate_full_scene({'shots':raw},count,inputs,scene,previous)); raw_scenes.append(raw)
        episode_checkpoint_write(path,cp)
    shots=[dict(sh,order=i+1) for i,sh in enumerate(previous)]
    return dict(engine=EPISODE_ENGINE,screenplay_engine='screenplay_first_v1',screenplay=screenplay,editorial_findings=screenplay_review(raw_scenes),inputs_sha256=fingerprint,arc_version=inputs['arc_version'],target_seconds=inputs['minutes']*60,planned_frames=len(shots)*EPISODE_SHOT_FRAMES,outline=outline,raw_scenes=raw_scenes,shots=shots)


def cinematic_direction(draft):
    """Deterministic direction pass. Never rewrites story, actor, dialogue or timing."""
    shots=draft['shots']; raw=[row for scene in draft['raw_scenes'] for row in scene]
    if len(raw)!=len(shots): raise ValueError('Direction source length mismatch')
    cast_by_scene={}
    for sh in shots:
        if sh['dialogue'] and sh['character']:
            cast=cast_by_scene.setdefault(sh['scene'],[])
            if sh['character'] not in cast: cast.append(sh['character'])
    axes={}
    for sh in shots:
        if sh['character']:
            cast=axes.setdefault(sh['location'],[])
            if sh['character'] not in cast: cast.append(sh['character'])
    out=[]
    for i,(sh,row) in enumerate(zip(shots,raw)):
        if sh['order']!=i+1 or sh['dialogue']!=row['dialogue'].strip(): raise ValueError('Direction source order/dialogue mismatch')
        text=sh['prompt']; low=text.casefold(); actor=bool(sh['character'])
        if re.search(r'\b(macro|insert|detail|extreme close-up of)\b',low): framing='insert'
        elif 'over-shoulder' in low or 'over-the-shoulder' in low: framing='over_shoulder'
        elif re.search(r'\bwide\b',low): framing='wide'
        elif 'medium' in low: framing='medium'
        elif 'close-up' in low or 'tight' in low: framing='close'
        elif 'profile' in low: framing='profile'
        else: framing='unspecified'
        original_framing=framing
        # Resolve an incompatible speaking insert/OTS/profile without rewriting dialogue or action.
        # Existing actor reference generator requires a visible, appropriately sized face.
        if actor and sh['dialogue']:
            if framing=='insert':
                text=re.sub(r'^(?:Overhead insert|Insert),\s*', 'Medium three-quarter shot, ', text, flags=re.I)
                framing='medium'
            elif framing=='over_shoulder':
                text=re.sub(r'^Over-shoulder view', 'Medium three-quarter view', text, flags=re.I)
                framing='medium'
            elif framing=='profile':
                text=re.sub(r'^Profile shot', 'Medium three-quarter shot', text, flags=re.I)
                framing='medium'
            text=text.replace('Daniel follows the recording on the desk from offscreen', 'Daniel follows the recording on the desk, seated in view')
            text=text.replace('while holding her breath', 'with restrained apprehension')
            text=re.sub(r'\bprofile\b', 'three-quarter view', text, flags=re.I)
            text=re.sub(r'\bside close-up\b', 'three-quarter close-up', text, flags=re.I)
            if framing=='unspecified':
                text='Medium close-up with visible face. '+text
                framing='medium'
        if not actor and framing=='unspecified':
            framing='insert'
            text='Object detail composition. '+text
        notes=['Preserve established location geometry, wardrobe, lighting and object states. One continuous shot, no internal cuts.']
        warnings=[]
        if actor:
            notes.append('Restrained believable performance; preserve facial identity. No extra people in frame.')
            if sh['dialogue']:
                notes.append('Keep the speaking face unobstructed and mouth visible for downstream lip sync.')
                if framing in ('insert','over_shoulder','wide','profile') or 'profile' in low or 'overhead' in low:
                    warnings.append('Speaking face visibility needs review; use a shot-specific reference.')
            else: notes.append('No speech; natural silent reaction or action.')
        else:
            notes.append('Object or environment coverage; no visible people or invented readable text.')
        if framing=='unspecified': warnings.append('Framing not explicit; review composition.')
        if framing!=original_framing: warnings.append('Camera composition adapted for visible speech or object coverage; review reference.')
        if framing in ('insert','wide','over_shoulder','profile') or not actor or 'overhead' in low:
            warnings.append('Shot-specific reference recommended; base portrait/location may not match framing.')
        if re.search(r'\b(clock|watch|timestamp|indicator|lamp|recorder|logbook|index|code|waveform)\b',low):
            warnings.append('Continuity-critical prop/state: verify reference and rendered result; exact text/time is not guaranteed.')
        cast=axes.get(sh['location'],[])
        if sh['dialogue'] and len(cast)==2 and framing in ('medium','close','profile') and not any(x in low for x in ('clock','watch','recorder','monitor','display','logbook','receiver','notes','equipment','headphone','index','overhead')):
            side='left' if sh['character']==cast[0] else 'right'
            notes.append(f'For dialogue coverage, when addressing the offscreen partner, look screen-{side}; maintain the established axis. Do not redirect object-focused actions.')
        else: side=''
        if i and shots[i-1]['scene']==sh['scene'] and shots[i-1]['character']==sh['character'] and framing in ('close','medium'):
            warnings.append('Adjacent same-subject coverage: review cut and avoid jump cut.')
        prompt=text+' '+ ' '.join(notes)
        if len(prompt)>1800: raise ValueError('Directed prompt exceeds limit')
        out.append(dict(order=i+1,scene=sh['scene'],title=sh['title'],character=sh['character'],speaker=row['character'],dialogue=sh['dialogue'],framing=framing,eyeline=side,prompt=prompt,warnings=warnings))
    return dict(engine='cinematic_direction_v2',source_sha256=quality_digest(draft),shots=out,warning_count=sum(len(x['warnings']) for x in out))


def apply_full_episode_draft(db,item, quality="wan_high", direction_sha256=None):
    inputs=episode_inputs(db,item); draft=item['body'].get(EPISODE_DRAFT_FIELD)
    if not isinstance(draft,dict) or draft.get('engine')!=EPISODE_ENGINE or draft.get('inputs_sha256')!=quality_digest(inputs): raise ValueError('Draft missing or inputs changed; regenerate before applying')
    counts=episode_scene_counts(inputs['minutes']); outline=validate_episode_outline({'scenes':draft.get('outline')},counts)
    raw=draft.get('raw_scenes'); shots=[]
    if not isinstance(raw,list) or len(raw)!=len(counts): raise ValueError('Incomplete draft')
    for i,scene in enumerate(raw): shots.extend(validate_full_scene({'shots':scene},counts[i],inputs,outline[i],shots))
    shots=[dict(sh,order=i+1) for i,sh in enumerate(shots)]
    if shots!=draft.get('shots'): raise ValueError('Draft shot data changed')
    if quality not in ('wan_high','wan_optimized'): raise ValueError('Unsupported episode quality')
    if draft.get('screenplay_engine') == 'screenplay_first_v1':
        screenplay=draft.get('screenplay')
        if not isinstance(screenplay,list) or len(screenplay)!=len(counts): raise ValueError('Incomplete locked screenplay')
        for i,beats in enumerate(screenplay): validate_screenplay_coverage(raw[i],validate_screenplay({'beats':beats},counts[i],inputs))
    direction=None
    if direction_sha256 is not None:
        direction=cinematic_direction(draft)
        if quality_digest(direction)!=direction_sha256: raise ValueError('Direction preview changed; review again')
    names={v:k for k,v in inputs['character_names'].items()}
    script=[]
    for sh in shots:
        script.append(f"{sh['scene']} / SHOT {sh['order']} — {sh['title']}\n{sh['prompt']}" + (f"\n{names[sh['character']].upper()}: {sh['dialogue']}" if sh['dialogue'] else ''))
        if direction:
            directed=direction['shots'][sh['order']-1]
            insert(db,item['id'],'shot',dict(sh,quality=quality,prompt=directed['prompt'],direction_notes=json.dumps(directed,ensure_ascii=False)))
        else:
            insert(db,item['id'],'shot',dict(sh,quality=quality))
    body=dict(item['body'],script='\n\n'.join(script),summary=inputs['plan']['synopsis'])
    db.execute('UPDATE records SET body=?, revision=revision+1 WHERE id=?',(json.dumps(body),item['id']))
    return get(db,item['id'])


def audio_node(kind, **inputs):
    return {'class_type': kind, 'inputs': inputs}


def generative_graph(kind, text, seconds, seed, prefix):
    n = audio_node
    if kind == 'music':
        return {
            '1': n('UNETLoader', unet_name='acestep_v1.5_turbo.safetensors', weight_dtype='default'),
            '2': n('DualCLIPLoader', clip_name1='qwen_0.6b_ace15.safetensors', clip_name2='qwen_1.7b_ace15.safetensors', type='ace', device='default'),
            '3': n('VAELoader', vae_name='ace_1.5_vae.safetensors'),
            '4': n('TextEncodeAceStepAudio1.5', clip=['2',0], tags=text, lyrics='[Instrumental]', seed=seed, bpm=70, duration=seconds, timesignature='4', language='en', keyscale='D minor', generate_audio_codes=True, cfg_scale=2.0, temperature=.85, top_p=.9, top_k=0, min_p=0.0),
            '5': n('ConditioningZeroOut', conditioning=['4',0]),
            '6': n('EmptyAceStep1.5LatentAudio', seconds=seconds, batch_size=1),
            '7': n('ModelSamplingAuraFlow', model=['1',0], shift=3.0),
            '8': n('KSampler', model=['7',0], positive=['4',0], negative=['5',0], latent_image=['6',0], seed=seed, steps=8, cfg=1.0, sampler_name='euler', scheduler='simple', denoise=1.0),
            '9': n('VAEDecodeAudio', samples=['8',0], vae=['3',0]),
            '10': n('SaveAudio', audio=['9',0], filename_prefix=prefix)}
    return {
        '1': n('CheckpointLoaderSimple', ckpt_name='stable_audio_3_small_sfx.safetensors'),
        '2': n('CLIPLoader', clip_name='t5gemma_b_b_ul2.safetensors', type='stable_audio', device='default'),
        '3': n('CLIPTextEncode', clip=['2',0], text=text),
        '4': n('CLIPTextEncode', clip=['2',0], text=''),
        '5': n('EmptyLatentAudio', seconds=seconds, batch_size=1),
        '6': n('KSampler', model=['1',0], positive=['3',0], negative=['4',0], latent_image=['5',0], seed=seed, steps=8, cfg=1.0, sampler_name='lcm', scheduler='simple', denoise=1.0),
        '7': n('VAEDecodeAudio', samples=['6',0], vae=['1',2]),
        '8': n('SaveAudio', audio=['7',0], filename_prefix=prefix)}


def generate_audio_clip(kind, text, seconds, seed, target):
    from urllib.parse import urlencode
    from media import cool_gpu
    cool_gpu()
    q = request(COMFY, '/queue')
    if q.get('queue_running') or q.get('queue_pending'):
        raise RuntimeError('ComfyUI busy. No audio tracks replaced.')
    graph = generative_graph(kind, text, max(1.0, round(seconds, 2)), seed, 'audio/cinema_' + uuid4().hex)
    job = request(COMFY, '/prompt', {'prompt': graph, 'client_id': 'cinema-generative-audio'})
    if job.get('node_errors') or not job.get('prompt_id'):
        raise RuntimeError(f'Audio submission rejected: {job}')
    task = job['prompt_id']
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        hist = request(COMFY, '/history/' + task).get(task)
        if hist:
            if hist.get('status', {}).get('status_str') != 'success':
                raise RuntimeError(f'Audio generation failed: {hist.get("status")}')
            output = hist.get('outputs', {}).get('10' if kind == 'music' else '8', {})
            items = output.get('audio', [])
            if len(items) != 1:
                raise RuntimeError('Expected exactly one SaveAudio output.')
            item = items[0]
            if item.get('type') != 'output' or not item.get('filename', '').lower().endswith('.flac'):
                raise RuntimeError('Unexpected audio output descriptor.')
            target.write_bytes(request(COMFY, '/view?' + urlencode({k:item[k] for k in ('filename','subfolder','type')}), raw=True, timeout=120))
            return
        time.sleep(2)
    raise RuntimeError(f'Audio job {task} timed out. Inspect ComfyUI before retrying.')


def prepare_audio_clip(source, target, seconds, kind):
    """Bounded gain staging, exact sample length, gentle boundary fades."""
    _, duration = probe(source, 'audio')
    if not math.isfinite(duration) or duration < seconds - .15:
        raise ValueError(f'{kind}: generated audio is too short ({duration:.2f}s).')
    proc = subprocess.run(['ffmpeg','-nostdin','-hide_banner','-i',str(source),'-t',str(seconds),'-af','volumedetect','-f','null','-'], capture_output=True, text=True, timeout=120)
    mean = re.search(r'mean_volume:\s*(-?[\d.]+) dB', proc.stderr)
    peak = re.search(r'max_volume:\s*(-?[\d.]+) dB', proc.stderr)
    if proc.returncode or not mean or not peak:
        raise RuntimeError(f'{kind}: cannot measure generated audio.')
    rms, pk = float(mean[1]), float(peak[1])
    if pk < -75 or rms < -80:
        raise ValueError(f'{kind}: generated audio is effectively silent.')
    desired = {'music':-22, 'ambience':-32, 'effects':-24}[kind]
    gain = min(30., desired-rms, -2.-pk)
    fade = min(.35 if kind == 'music' else .12, seconds/4)
    samples = round(seconds*48000)
    ffmpeg('-i',source,'-af',f'aresample=48000,aformat=channel_layouts=stereo,volume={gain}dB,apad,atrim=end_sample={samples},afade=t=in:d={fade},afade=t=out:st={seconds-fade}:d={fade}', '-c:a','pcm_s16le','-ar',48000,'-ac',2,target)
    print(f'AI AUDIO LEVEL: {kind} RMS={rms:.1f} peak={pk:.1f} gain={gain:.1f} dB', flush=True)
    return {'kind':kind,'rms_dbfs':rms,'peak_dbfs':pk,'gain_db':round(gain,2)}


def audio_timeline(db, episode):
    plan=[]; elapsed=0
    for shot in children(db, episode['id'], 'shot'):
        b=shot['body']; speaking=bool(str(b.get('dialogue') or '').strip())
        source=b.get('synced') if speaking else b.get('video')
        if not source: raise ValueError(f"{b.get('title','Shot')} needs its final moving clip before audio generation.")
        stream, length=probe(asset(source))
        length=float(stream.get("duration") or length)
        start=float(b.get('in_point') or 0); end=float(b.get('out_point') or length)
        if not 0 <= start < end <= length+.02 or (speaking and (start>0 or end<length-.02)):
            raise ValueError('Invalid timeline trim or untrimmed dialogue clip.')
        samples=round((min(end,length)-start)*48000)
        if samples<1: raise ValueError('Empty shot.')
        loc=get(db,b['location'])['body'] if b.get('location') else {}
        title=str(b.get('title') or '')
        cue=''
        if re.search(r'\b(pulse sounds|static burst|radio crackle|interference sounds|carrier returns|carrier indicator flickering back|unexpected returning sound)\b',title,re.I): cue='Brief analog receiver static burst or electronic radio pulse, realistic subtle equipment sound'
        elif re.search(r'\b(door|knock)\b',title,re.I): cue='Realistic door movement or knock, natural room acoustics'
        elif re.search(r'\b(footstep|footsteps|walking)\b',title,re.I): cue='Natural footsteps on the floor, realistic foley'
        elif re.search(r'\b(alarm|siren)\b',title,re.I): cue='Realistic alarm warning sound'
        plan.append(dict(start=elapsed, samples=samples, location=b.get('location',''), scene=str(b.get('scene') or ''), title=title, description=str(loc.get('description') or loc.get('title') or 'quiet room'), cue=cue))
        elapsed+=samples
    if not 0<elapsed<=1800*48000: raise ValueError('Audio generation requires a completed timeline up to 30 minutes.')
    return plan,elapsed


def audio_sections(plan, max_samples=60*48000, by_scene=False):
    """Partition consecutive location/scene ranges with only the overlapping shot context."""
    if max_samples<1: raise ValueError('Invalid audio section length.')
    group=[]; key=None
    def chunks(shots):
        start=shots[0]['start']; stop=shots[-1]['start']+shots[-1]['samples']
        while start<stop:
            end=min(stop,start+max_samples)
            yield [s for s in shots if s['start']<end and s['start']+s['samples']>start],end-start
            start=end
    for shot in plan:
        current=(shot['location'],shot['scene'] if by_scene else '')
        if group and current!=key:
            yield from chunks(group); group=[]
        group.append(shot); key=current
    if group: yield from chunks(group)


def automatic_audio(db, episode, folder, force=False):
    import wave, hashlib
    keys=('music','ambience','effects')
    if not force and any(episode['body'].get(k) for k in keys):
        raise ValueError('Audio tracks already exist. Use explicit replacement confirmation.')
    plan,total=audio_timeline(db,episode)
    seed=int.from_bytes(hashlib.sha256(episode['id'].encode()).digest()[:4],'big')
    reports=[]; counter=0
    def render(kind,text,n):
        nonlocal counter
        counter+=1
        raw=folder/f'gen-{counter}.flac'; out=folder/f'gen-{counter}.wav'
        generate_audio_clip(kind,text,n/48000,(seed+counter)%2**32,raw)
        reports.append(dict(prepare_audio_clip(raw,out,n/48000,kind),seconds=n/48000,seed=(seed+counter)%2**32,prompt=text))
        raw.unlink()
        return out
    def silence(writer,n):
        while n:
            size=min(n,48000); writer.writeframesraw(b'\0'*(size*4)); n-=size
    def append(writer,path,n):
        with wave.open(str(path),'rb') as reader:
            if (reader.getnchannels(),reader.getsampwidth(),reader.getframerate(),reader.getnframes())!=(2,2,48000,n):
                raise RuntimeError('Prepared audio sample count or format mismatch.')
            while data:=reader.readframes(48000): writer.writeframesraw(data)
        path.unlink()
    def writer(path):
        w=wave.open(str(path),'wb'); w.setparams((2,2,48000,0,'NONE','not compressed')); return w
    paths={k:folder/(k+'.wav') for k in keys}
    context=' '.join(str(episode['body'].get(k) or '') for k in ('title','summary','script'))[:700]
    release_comfy()
    with writer(paths['music']) as music:
        for shots,n in audio_sections(plan, by_scene=True):
            scene='; '.join(s['title']+' '+s['scene'] for s in shots)[:500]
            text=f'Cinematic instrumental film underscore, emotionally appropriate to story: {context}. Scene: {scene}. Restrained dynamics suitable beneath dialogue, coherent restrained motif, consistent instrumental palette throughout the episode, avoid abrupt musical changes, no singing, no lyrics, no vocals.'
            append(music,render('music',text,n),n)
    release_comfy()
    with writer(paths['ambience']) as ambience:
        for shots,n in audio_sections(plan):
            text=f'Realistic continuous environmental ambience, {shots[0]["description"][:700]}, natural acoustics, subtle steady background, no music, no speech.'
            append(ambience,render('ambience',text,n),n)
    with writer(paths['effects']) as effects:
        for shot in plan:
            n=shot['samples']
            if shot['cue']:
                lead=min(round(.25*48000),n//10); length=min(n-lead,5*48000)
                silence(effects,lead)
                append(effects,render('effects',shot['cue']+', isolated sound effect, no music, no intelligible voices',length),length)
                silence(effects,n-lead-length)
            else: silence(effects,n)
    for p in paths.values():
        with wave.open(str(p),'rb') as w:
            if w.getnframes()!=total: raise RuntimeError('Final audio timeline duration mismatch.')
    return {**{k:publish(p,'.wav') for k,p in paths.items()},'music_volume':35,'ambience_volume':40,'effects_volume':35,'audio_engine':'generative-02.13.4.5','audio_duration':round(total/48000,3),'audio_quality':reports}


def audio_mix_graph(filters, music_index):
    # Sidechain from dialogue/master audio. Preserve the audible master via asplit.
    filters = list(filters)
    count = len(filters)
    base = '[0:a]'
    if music_index is not None:
        filters.extend(['[0:a]asplit=2[dialogue][side]',
                        f'[a{music_index}][side]sidechaincompress=threshold=0.025:ratio=6:attack=25:release=350:makeup=1[ducked]'])
        base = '[dialogue]'
    mix = base + ''.join('[ducked]' if i == music_index else f'[a{i}]' for i in range(1,count+1))
    return ';'.join([*filters, mix + f'amix=inputs={count+1}:duration=first:normalize=0,alimiter=limit=0.95:level=false:latency=true[a]'])


MASTER_I = -16.0
MASTER_TP = -2.0  # AAC encoding headroom below the delivery ceiling of -1.5 dBTP.
MASTER_LRA = 11.0


def measure_audio(path, peak=MASTER_TP):
    result = subprocess.run(['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'info',
                             '-i', str(path), '-map', '0:a:0', '-vn', '-af',
                             f'loudnorm=I={MASTER_I}:TP={peak}:LRA={MASTER_LRA}:print_format=json',
                             '-f', 'null', '-'], capture_output=True, text=True, timeout=1200)
    if result.returncode:
        raise RuntimeError('Audio measurement failed: ' + result.stderr[-2000:])
    blocks = re.findall(r'\{[^{}]*"input_i"[^{}]*\}', result.stderr)
    if not blocks:
        raise RuntimeError('FFmpeg loudness measurements missing.')
    data = json.loads(blocks[-1])
    return {key: float(data[key]) for key in ('input_i', 'input_tp', 'input_lra', 'input_thresh', 'target_offset')}


def master_audio(source, output, samples=None):
    exact = f",aresample=48000,apad,atrim=end_sample={samples}" if samples is not None else ""
    before = measure_audio(source)
    if not math.isfinite(before['input_i']):
        if before['input_tp'] == -math.inf:
            ffmpeg('-i', source, '-map', '0:v:0', '-map', '0:a:0', '-c:v', 'copy', '-af', 'aresample=48000'+exact, '-c:a', 'aac', '-b:a', '256k', '-ar', 48000, '-ac', 2, '-movflags', '+faststart', output)
            return {'status': 'silent', 'integrated_lufs': None, 'true_peak_dbtp': None}
        raise ValueError('Audio is below the loudness measurement gate; cannot master reliably.')
    if not all(math.isfinite(v) for v in before.values()):
        raise ValueError('Invalid loudness measurement.')
    # Use the measured values; FFmpeg may choose dynamic mode if linear gain would clip.
    for peak in (MASTER_TP, MASTER_TP - 1.0):
        if peak != MASTER_TP:
            before = measure_audio(source, peak)
        filt = (f'loudnorm=I={MASTER_I}:TP={peak}:LRA={MASTER_LRA}'
                f':measured_I={before["input_i"]}:measured_TP={before["input_tp"]}'
                f':measured_LRA={before["input_lra"]}:measured_thresh={before["input_thresh"]}'
                f':offset={before["target_offset"]}:linear=true:print_format=summary')
        ffmpeg('-i', source, '-map', '0:v:0', '-map', '0:a:0', '-c:v', 'copy', '-af', filt+exact,
               '-c:a', 'aac', '-b:a', '256k', '-ar', 48000, '-ac', 2, '-movflags', '+faststart', output)
        after = measure_audio(output)
        if math.isfinite(after['input_i']) and math.isfinite(after['input_tp']) and after['input_tp'] <= -1.5:
            return {'status': 'pass' if abs(after['input_i'] - MASTER_I) <= 1 else 'outside_loudness_target',
                    'input_lufs': before['input_i'], 'integrated_lufs': after['input_i'],
                    'true_peak_dbtp': after['input_tp'], 'lra_lu': after['input_lra'], 'target_lufs': MASTER_I}
    raise ValueError('Mastered audio exceeds delivery true-peak ceiling; export not published.')


def edit_video_info(path):
    from fractions import Fraction
    from media import run
    info=json.loads(run('ffprobe','-v','error','-select_streams','v:0','-count_frames','-show_streams','-of','json',path))['streams'][0]
    return int(info['width']),int(info['height']),Fraction(info['avg_frame_rate']),int(info['nb_read_frames'])


def assemble_edit_timeline(folder, audio_cuts, dialogue, fps):
    import wave
    lines=[]; captions=[]; frames=0; samples=0
    pcm=folder/'dialogue-timeline.wav'
    with wave.open(str(pcm),'wb') as out:
        out.setparams((2,2,48000,0,'NONE','not compressed'))
        for i,(source,start,has_audio,speaking) in enumerate(audio_cuts):
            segment=folder/f'cut-{i:04}.mp4'
            _,_,rate,n=edit_video_info(segment)
            if rate!=fps or n<1: raise RuntimeError('Invalid edit cut frame rate or count.')
            next_samples=round((frames+n)*48000/fps)
            count=next_samples-samples
            video=folder/f'picture-{i:04}.mp4'
            ffmpeg('-i',segment,'-map','0:v:0','-c:v','copy','-an',video)
            # FFmpeg concat stores durations in integer microseconds. Round cumulative
            # boundaries, not each independent cut, to avoid long-timeline clock drift.
            from fractions import Fraction
            before_us=round(Fraction(frames*1000000,fps))
            after_us=round(Fraction((frames+n)*1000000,fps))
            us=after_us-before_us
            lines.extend([f"file '{video.name}'",f'duration {us//1000000}.{us%1000000:06d}'])
            if has_audio:
                cut=folder/'dialogue-cut.wav'
                ffmpeg('-ss',start,'-i',source,'-map','0:a:0','-af',f'aresample=48000,aformat=channel_layouts=stereo,apad,atrim=end_sample={count}','-c:a','pcm_s16le','-ar',48000,'-ac',2,cut)
                with wave.open(str(cut),'rb') as r:
                    if (r.getnchannels(),r.getsampwidth(),r.getframerate(),r.getnframes())!=(2,2,48000,count): raise RuntimeError('Dialogue cut sample count mismatch.')
                    while data:=r.readframes(48000): out.writeframesraw(data)
                cut.unlink()
            else:
                if speaking: raise ValueError('Missing dialogue audio.')
                remaining=count
                while remaining:
                    k=min(48000,remaining); out.writeframesraw(bytes(k*4)); remaining-=k
            if speaking: captions.append((frames/fps,(frames+n)/fps,dialogue[i]))
            frames+=n; samples=next_samples
    playlist=folder/'picture-list.txt'; playlist.write_text('\n'.join(lines),encoding='ascii')
    picture=folder/'picture.mp4'
    ffmpeg('-f','concat','-safe',1,'-i',playlist,'-map','0:v:0','-c:v','copy','-video_track_timescale',str(fps*1000),picture)
    master=folder/'master.mov'
    ffmpeg('-i',picture,'-i',pcm,'-map','0:v:0','-map','1:a:0','-c','copy',master)
    return master,frames/fps,captions,{'frames':frames,'samples':samples}


def validate_delivery(path,width,height,fps,frames,samples):
    w,h,rate,n=edit_video_info(path)
    if (w,h,rate,n)!=(width,height,fps,frames):
        raise RuntimeError(f'Delivery picture geometry or frame count mismatch: expected {width}x{height} {fps} FPS {frames} frames; actual {w}x{h} {rate} FPS {n} frames; file={path}')
    a,duration=probe(path,'audio'); v,_=probe(path,'video')
    ad=float(a.get('duration') or duration); vd=float(v.get('duration') or frames/fps)
    if (int(a.get('sample_rate',0)),int(a.get('channels',0)),a.get('codec_name'))!=(48000,2,'aac') or v.get('codec_name')!='h264': raise RuntimeError('Invalid delivery codecs or audio format.')
    if abs(ad-samples/48000)>.025 or abs(vd-frames/fps)>.001 or abs(ad-vd)>.025: raise RuntimeError('Delivery audio/video timing mismatch.')
    return {'frames':frames,'samples':samples,'video_seconds':vd,'audio_seconds':ad,'difference_ms':round(abs(ad-vd)*1000,3)}


def export(db, episode, folder, ai=False):
    series = chain(db, episode)['body']
    width, height, fps = (int(series.get(k) or fallback) for k, fallback in
                          [('width', 1920), ('height', 1080), ('fps', 24)])
    if not (320 <= width <= 3840 and 180 <= height <= 2160 and width % 2 == height % 2 == 0
            and 8 <= fps <= 60):
        raise ValueError('Export requires even dimensions within 320x180 to 3840x2160 and 8–60 FPS.')
    shots = children(db, episode['id'], 'shot')
    if not shots:
        raise ValueError('Add shots before exporting.')
    if ai and (width, height, fps) != (1920, 1080, 24):
        raise ValueError("AI upscale requires 1920x1080 at 24 FPS.")
    ai_cuts = []
    audio_cuts = []
    for i, shot in enumerate(shots):
        body = shot['body']
        speaking = bool(body.get('dialogue', '').strip())
        source = body.get('synced') if speaking else body.get('video')
        if not source:
            raise ValueError(f"{body.get('title', i + 1)} requires " +
                             ('a lip-synced clip.' if speaking else 'a moving clip.'))
        path = asset(source)
        stream, duration = probe(path)
        duration = float(stream.get("duration") or duration)
        if ai and (stream["width"], stream["height"]) != (832, 480):
            raise ValueError(f"AI upscale requires 832x480 source clips: {body.get('title', i+1)}")
        start = float(body.get('in_point') or 0)
        end = float(body.get('out_point') or duration)
        if not 0 <= start < end <= duration + 0.02:
            raise ValueError(f"{body.get('title', i + 1)} has invalid trim points for its {duration:.2f}s clip.")
        if speaking and (start > 0 or end < duration - 0.02):
            raise ValueError(f"{body.get('title', i + 1)} contains dialogue. Supply a pretrimmed synchronized clip.")
        duration = min(end, duration) - start
        try:
            probe(path, 'audio')
            audio_input = ['-map', '0:a:0']
        except ValueError:
            if speaking:
                raise ValueError(f'{path.name} is missing its dialogue audio.')
            audio_input = ['-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo', '-map', '1:a:0']
        audio_cuts.append((path, start, audio_input == ['-map', '0:a:0'], speaking))
        segment = f'cut-{i:04}.mp4'
        if ai:
            ai_cuts.append({'source': str(path.resolve()), 'target': str((folder / segment).resolve()),
                            'start': start, 'duration': duration, 'has_audio': audio_input == ['-map', '0:a:0'],
                            'dialogue': body['dialogue'] if speaking else ''})
        else:
            ffmpeg('-ss', start, '-i', path, *audio_input, '-map', '0:v:0', '-t', duration, '-af', 'apad',
                   '-vf', VIDEO_FILTER.format(w=width, h=height, fps=fps), '-c:v', 'libx264',
                   '-preset', 'slow', '-crf', '17', '-threads', '2', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
                   '-ar', 48000, '-ac', 2, folder / segment)

    upscale_report = None
    if ai:
        from upscale_export import render_episode_cuts, count_video, digest, MODEL_PATH
        # Retain completed AI cuts outside TemporaryDirectory. Bind reuse to exact
        # source bytes, trim, engine/model bytes and output hashes. Never reuse an
        # unverified partial render or silently switch to a lower quality method.
        identity = {'schema': 1, 'engine': digest(ROOT/'upscale_export.py'),
                    'model': digest(MODEL_PATH), 'cuts': [
                        {**{k:v for k,v in cut.items() if k!='target'},
                         'sha256': digest(Path(cut['source']))} for cut in ai_cuts]}
        cache = DATA/'delivery-cache'/episode['id']/quality_digest(identity)
        cache.parent.mkdir(parents=True,exist_ok=True)
        checkpoint = cache/'verified-upscale.json'
        if cache.exists() and not checkpoint.is_file():
            cache.rename(cache.with_name(cache.name+'-incomplete-'+uuid4().hex))
        cache.mkdir(exist_ok=True)
        folder = cache
        for i,cut in enumerate(ai_cuts):
            cut['target']=str((folder/f'cut-{i:04}.mp4').resolve())
        if checkpoint.is_file():
            saved=json.loads(checkpoint.read_text(encoding='utf-8'))
            if saved['identity']!=identity: raise RuntimeError('Upscale cache identity mismatch.')
            upscale_report=saved['report']
            checks=saved['files']
            if len(checks)!=len(ai_cuts): raise RuntimeError('Upscale cache count mismatch.')
            for cut,check in zip(ai_cuts,checks):
                path=Path(cut['target'])
                if check['name']!=path.name or digest(path)!=check['sha256'] or count_video(path)!=(1920,1080,'24/1',check['frames']):
                    raise RuntimeError(f'Upscale cache verification failed: {path}')
            if sum(c['frames'] for c in checks)!=upscale_report['frames']: raise RuntimeError('Upscale cache frame count mismatch.')
            print(f'VERIFIED AI UPSCALE REUSED: {folder}',flush=True)
        else:
            release_comfy()
            from media import cool_gpu
            cool_gpu()
            upscale_report = render_episode_cuts(ai_cuts, folder)
            checks=[]
            for cut,source,entry in zip(ai_cuts,identity['cuts'],upscale_report['cuts']):
                path=Path(cut['target'])
                n=entry['frames']
                if digest(Path(cut['source']))!=source['sha256'] or entry['source_sha256']!=source['sha256'] or entry['target']!=path.name or count_video(path)!=(1920,1080,'24/1',n):
                    raise RuntimeError(f'AI cut verification failed: {path}')
                checks.append({'name':path.name,'sha256':digest(path),'frames':n})
            if len(checks)!=len(ai_cuts) or sum(c['frames'] for c in checks)!=upscale_report['frames']: raise RuntimeError('AI upscale report frame count mismatch.')
            pending=checkpoint.with_suffix('.tmp')
            pending.write_text(json.dumps({'identity':identity,'report':upscale_report,'files':checks},ensure_ascii=False),encoding='utf-8')
            pending.replace(checkpoint)
            print(f'VERIFIED AI UPSCALE SAVED: {folder}',flush=True)
    def timestamp(seconds):
        millis = round(seconds * 1000)
        return f'{millis//3600000:02}:{millis//60000%60:02}:{millis//1000%60:02},{millis%1000:03}'

    # Concatenate video-only cuts with exact frame durations, and rebuild dialogue
    # from original source audio on a single PCM timeline (no per-cut AAC priming).
    master, elapsed, captions, timeline_report = assemble_edit_timeline(
        folder, audio_cuts, [shot['body'].get('dialogue','') for shot in shots], fps)
    picture_info=edit_video_info(master)
    expected_picture=(width,height,fps,timeline_report['frames'])
    if picture_info!=expected_picture:
        raise RuntimeError(f'Edit timeline mismatch before mastering: expected {expected_picture}; actual {picture_info}; file={master}')
    inputs, filters = [], []
    music_index = None
    for key, gain in [('music', 0.18), ('ambience', 0.32), ('effects', 0.55)]:
        if episode['body'].get(key):
            configured = episode['body'].get(key + '_volume', '')
            if configured != '':
                percentage = float(configured)
                if not 0 <= percentage <= 100:
                    raise ValueError(f'{key.capitalize()} volume must be between 0 and 100.')
                gain = percentage / 100
            index = len(filters) + 1
            inputs.extend(['-i', asset(episode['body'][key])])
            if key == 'music':
                music_index = index
            filters.append(f"[{index}:a]aresample=48000,aformat=channel_layouts=stereo,volume={gain},apad,atrim=end_sample={timeline_report['samples']}[a{index}]")
    mixed = folder / 'mixed.mp4'
    output = folder / 'episode.mp4'
    if filters:
        graph = audio_mix_graph(filters, music_index)
        ffmpeg('-i', master, *inputs, '-filter_complex', graph, '-map', '0:v', '-map', '[a]',
               '-c:v', 'copy', '-c:a', 'pcm_s16le', mixed.with_suffix('.mov'))
        mixed = mixed.with_suffix('.mov')
    else:
        mixed = mixed.with_suffix('.mov')
        ffmpeg('-i', master, '-c', 'copy', mixed)
    report = master_audio(mixed, output, samples=timeline_report['samples'])
    report['timeline'] = validate_delivery(output, width, height, fps, timeline_report['frames'], timeline_report['samples'])
    if any(c[3] for c in audio_cuts) and report['status'] != 'pass':
        raise ValueError('Dialogue export did not meet mastering target; export not published.')
    if ai:
        if count_video(output) != (1920, 1080, '24/1', upscale_report['frames']):
            raise RuntimeError('Final AI episode frame count or format mismatch; export not published.')
    print('AUDIO MASTERING: ' + json.dumps(report), flush=True)
    updates = {'export': publish(output, '.mp4'), 'subtitles': '', 'audio_mastering': report}
    updates['upscale_mode'] = 'full_channels_last' if ai else 'lanczos'
    updates['upscale_report'] = upscale_report if ai else {}
    if captions:
        subtitles = folder / 'episode.srt'
        subtitles.write_text('\n\n'.join(f'{i}\n{timestamp(a)} --> {timestamp(b)}\n{text}'
                                         for i, (a, b, text) in enumerate(captions, 1)), encoding='utf-8')
        updates['subtitles'] = publish(subtitles, '.srt')
    return updates


REFERENCE_REVIEW_FIELDS = ('reference', 'reference_anchor', 'prompt', 'character', 'location', 'dialogue', 'direction_notes')


def reference_review_digest(body):
    reference = asset(body.get('reference') or '')
    return quality_digest({'fields': {k: body.get(k) or '' for k in REFERENCE_REVIEW_FIELDS},
                           'image_sha256': hashlib.sha256(reference.read_bytes()).hexdigest()})


def reference_reviewed(body):
    try:
        return bool(body.get('reference_review_sha256') and body['reference_review_sha256'] == reference_review_digest(body))
    except (ValueError, OSError):
        return False


def directed_reference_instruction(body, character, location, style):
    # Still composition is separate from motion direction. Keep locked dialogue and shot prompt unchanged.
    notes = json.loads(body['direction_notes'])
    framing = notes.get('framing') or 'insert'
    original = body.get('prompt') or ''
    action = original.split('Preserve established location geometry', 1)[0].strip()
    lighting = location.get('lighting_continuity') or (location.get('location_approved') or {}).get('lighting_continuity') or ''
    if body.get('character'):
        prefix = 'Exactly one actor prominently in foreground, chest-up medium shot, visible three-quarter face, entire head and chin in frame' if framing == 'medium' else 'Close-up of the actor' if framing == 'close' else 'Follow the specified camera framing'
        gaze = 'Natural off-camera gaze toward the equipment or scene partner; candid unposed performance; unobstructed mouth'
        if 'look directly into the camera' in original.casefold():
            gaze = 'Direct camera contact as explicitly directed; unobstructed mouth'
        parts = (prefix, action, gaze, character.get('appearance'), character.get('wardrobe'),
                 'Photorealistic film still, realistic skin texture, motivated practical lighting', location.get('description'), lighting, style)
    elif framing == 'wide':
        parts = (action, 'Photorealistic wide establishing composition, no people', location.get('description'), lighting, style)
    else:
        # A technical "needle" must be grounded as a pointer inside an instrument, not a free-standing object.
        text = action.casefold()
        physical = ''
        if ('receiver' in text or 'signal' in text) and ('needle' in text or 'meter' in text):
            physical = ('Extreme macro photograph of an analog signal strength meter built into the front panel of a shortwave radio communications receiver. '
                        'Large rectangular glass-covered moving-coil VU gauge filling the image, ivory dial face, black tick marks, thin black mechanical pointer pivoting over a curved graduated scale INSIDE the gauge, '
                        'dark brushed metal faceplate, small screws and tuning knobs at the edge of frame')
        elif 'carrier' in text and ('indicator' in text or 'lamp' in text):
            state = 'unlit' if any(x in text for x in ('extinguish', 'dark', 'unlit')) else 'green illuminated'
            physical = f'Extreme close-up of a small {state} LED status indicator embedded in a dark metal radio receiver faceplate, adjacent fixed tuning controls'
        parts = (physical, action, 'Photorealistic cinematic object detail, object fills most of the frame, tight crop, shallow depth of field, no people', lighting)
    return ', '.join(str(x) for x in parts if x), framing


def perform(action, id, force):
    with database() as db, tempfile.TemporaryDirectory(dir=DATA) as directory:
        folder = Path(directory)
        item = get(db, id)
        body = item['body']
        series = chain(db, item)
        characters = children(db, series['id'], 'character')
        locations = children(db, series['id'], 'location')
        character = next((entry['body'] for entry in characters if entry['id'] == body.get('character')), {})
        location = next((entry['body'] for entry in locations if entry['id'] == body.get('location')), {})
        summaries = [series['body'].get('style'), body.get('prompt'), character.get('appearance'),
                     character.get('wardrobe'), character.get('prompt'), location.get('description')]
        if item['kind'] in ('character', 'location'):
            summaries.extend([body.get('appearance'), body.get('description'), body.get('wardrobe')])
        prompt = ', '.join(value for value in summaries if value)
        if action == 'video':
            if body.get('video') and not force:
                return
            if body.get('direction_notes') and not reference_reviewed(body):
                raise ValueError('Directed shot requires a reviewed shot-specific reference. Approve the saved composition before rendering.')
            ref = body.get('reference') or character.get('reference') or location.get('reference')
            if not body.get('prompt'):
                raise ValueError('Write a shot prompt first.')
            quality = body.get('quality') or series['body'].get('quality') or 'cinema'
            seed = generation_seed(body.get('seed'))
            if quality in WAN_PROFILES:
                width, height, steps = WAN_PROFILES[quality]
                optimized = quality == 'wan_optimized'
                frames = int(body.get('wan_frames') or (121 if optimized else 49))
                if body.get('direction_notes') and body.get('dialogue', '').strip():
                    if not body.get('speech'):
                        raise ValueError('Generate English dialogue before directed video production.')
                    dialogue_timing(asset(body['speech']), frames / 24)
                mode = body.get('wan_mode') or 'text'
                if optimized and (frames != 121 or mode != 'image'):
                    raise ValueError('Wan Optimized requires Image-to-Video and 121 final frames.')
                if mode not in ('text', 'image'):
                    raise ValueError('Choose Text-to-Video or Image-to-Video.')
                if mode == 'image' and not ref:
                    raise ValueError('Image-to-Video needs a shot, character or location reference.')
                if mode == 'image' and not body.get('reference') and character.get('reference'):
                    require_portrait(asset(character['reference']))
                # Character portrait prompts can contain conflicting camera directions.
                # The shot defines staging; use only structured identity/location context.
                wan_prompt = ', '.join(value for value in (body.get('prompt'),
                    character.get('appearance'), character.get('wardrobe'),
                    location.get('description'), series['body'].get('style')) if value)
                if body.get('direction_notes') and mode != 'image':
                    raise ValueError('Directed Wan shots must use the approved reference in Image-to-Video mode.')
                if body.get('direction_notes') and not body.get('character'):
                    wan_prompt, _ = directed_reference_instruction(body, character, location, series['body'].get('style'))
                target, seconds = wan_motion(wan_prompt, folder, asset(ref) if mode == 'image' else None, frames, quality, seed)
                video = publish(target, '.mp4')
                updates = {'video': video, 'synced': '', 'native_video': '',
                           'native': f'{width}x{height} / 24 native FPS / {frames} frames / {steps} steps',
                           'last_engine': 'Wan 2.2', 'last_mode': mode,
                           'last_quality': quality, 'last_seed': seed, 'render_seconds': seconds,
                           'wan_seconds': '', 'rife_seconds': ''}
                if optimized:
                    timing = json.loads((folder / 'optimized-timing.json').read_text(encoding='utf-8'))
                    updates.update(native_video=publish(folder / 'motion-native.mp4', '.mp4'),
                                   native=f'{width}x{height} / 61 native frames / 8 steps / VAE 384 / RIFE x2 / 121 final frames at 24 FPS',
                                   last_engine='Wan 2.2 + RIFE', **timing)
            else:
                frames = int(body.get('frames') or 24)
                if frames not in (16, 24, 32):
                    raise ValueError('Choose 16, 24 or 32 AnimateDiff native frames.')
                width, height, steps = quality_profile(quality)
                if not body.get('reference') and character.get('reference'):
                    require_portrait(asset(character['reference']))
                target, seconds = motion(prompt, folder, asset(ref) if ref else None, frames, quality, seed)
                updates = {'video': publish(target, '.mp4'), 'synced': '',
                           'native_video': publish(folder / 'motion-native.mp4', '.mp4'),
                           'native': f'{width}x{height} / 8 native FPS / {frames} frames / {steps} steps',
                           'last_engine': 'AnimateDiff', 'last_mode': '',
                           'last_quality': quality, 'last_seed': seed, 'render_seconds': seconds,
                           'wan_seconds': '', 'rife_seconds': ''}
        elif action == 'scene_reference':
            quality = body.get('quality') or series['body'].get('quality') or 'cinema'
            if quality not in WAN_PROFILES:
                raise ValueError('Select a Wan quality profile first.')
            if body.get('direction_notes'):
                if not force and body.get('reference'):
                    return
                if body.get('video') or body.get('synced'):
                    raise ValueError('Existing directed video protected. Use a separate shot for new reference tests.')
                if not location.get('reference') or not body.get('prompt'):
                    raise ValueError('Directed reference requires a location reference and a shot prompt.')
                instruction, framing = directed_reference_instruction(body, character, location, series['body'].get('style'))
                anchor = asset(body['reference_anchor']) if body.get('reference_anchor') else None
                seed = generation_seed(body.get('seed'))
                if body.get('character'):
                    if not character.get('reference'):
                        raise ValueError('Selected character has no saved reference.')
                    candidate = generate_scene(instruction, asset(character['reference']), asset(location['reference']), folder, quality, seed, directed=True, anchor_path=anchor)
                else:
                    if body.get('dialogue'):
                        raise ValueError('Object reference cannot carry a visible speaking character.')
                    candidate = generate_object_reference(instruction, asset(location['reference']), folder, quality, seed, framing=framing, anchor_path=anchor)
                updates = {'reference': publish(candidate, '.png'), 'reference_review_sha256': ''}
            else:
                if not character.get('reference') or not location.get('reference'):
                    raise ValueError('Select a character and a location with saved references in Storyboard Editor.')
                if not body.get('prompt'):
                    raise ValueError('Write the shot prompt first.')
                scene_prompt = ', '.join(value for value in (
                    'Photorealistic single actor in a real location, medium close-up, entire head and shoulders visible, headroom, unobstructed mouth, cinematic lighting, environmental background',
                    body.get('prompt'), character.get('appearance'), character.get('wardrobe'),
                    location.get('description'), series['body'].get('style')) if value)
                candidate = generate_scene(scene_prompt, asset(character['reference']), asset(location['reference']),
                                           folder, quality, generation_seed(body.get('seed')))
                updates = {'reference': publish(candidate, '.png')}
        elif action == 'reference':
            if not prompt:
                raise ValueError('Describe the reference first.')
            previous = body.get('reference')
            if item['kind'] == 'character':
                portrait_prompt = ', '.join(value for value in (
                    'Photorealistic single person, one centered head and shoulders portrait, single camera view, neutral backdrop, entire face visible',
                    body.get('appearance'), body.get('body'), body.get('wardrobe'),
                    ', '.join(part.strip() for part in body.get('prompt', '').split(',')
                              if not part.strip().lower().startswith('no '))) if value)
                keep_master = bool(previous and not portrait_issue(asset(previous)))
                candidate = generate_portrait(portrait_prompt, folder)
                reference = publish(candidate, '.png')
                selected = previous if keep_master else reference
            else:
                comfy_frames(prompt, folder)
                reference = publish(folder / '0000.png', '.png')
                selected = reference
            references = dict.fromkeys(filter(None, [selected, reference, previous,
                                       *body.get('references', '').splitlines()]))
            updates = {'reference': selected, 'references': '\n'.join(references)}
        elif action == 'voice':
            dialogue = body.get('dialogue', '').strip()
            if not dialogue or not character.get('voice'):
                raise ValueError('Enter dialogue and select a character with an installed voice.')
            target = folder / 'line.wav'
            voice(dialogue, character['voice'], target)
            timing = {}
            quality = body.get('quality') or series['body'].get('quality') or 'cinema'
            if body.get('direction_notes') and quality in WAN_PROFILES:
                timing = dialogue_timing(target, int(body.get('wan_frames') or (121 if quality == 'wan_optimized' else 49)) / 24)
            updates = {'speech': publish(target, '.wav'), 'synced': '', **timing}
        elif action == 'lipsync':
            if not body.get('video') or not body.get('speech'):
                raise ValueError('Select a moving clip and generate or import its dialogue audio first.')
            started = time.monotonic()
            release_comfy()
            target = lip_sync(asset(body['video']), asset(body['speech']), folder,
                              preserve_reactions=bool(body.get('direction_notes')))
            updates = {'synced': publish(target, '.mp4'), 'lip_sync_seconds': round(time.monotonic() - started, 2)}
        elif action == 'audio':
            updates = automatic_audio(db, item, folder, force)
        elif action in ('export', 'export_ai'):
            updates = export(db, item, folder, ai=action == 'export_ai')
        elif action == 'season_arc':
            count, minutes = arc_settings(body)
            existing = arc_existing(db, item)
            if any(n > count for n in existing):
                raise ValueError('Plan cannot omit existing episodes')
            if not series['body'].get('bible_approved') or not series['body'].get('world_approved') or any(not r['body'].get('memory_approved') for r in characters) or any(not r['body'].get('location_approved') for r in locations):
                raise ValueError('Approve Series Bible, World State and all character/location memories first')
            source = arc_source(db, id)
            context = dict(series=script_world_context(script_series_context(series['body'])), characters=[script_character_context(r) for r in characters], locations=[script_location_context(r['body']) for r in locations], existing_episodes=source, season={k:v for k,v in body.items() if k not in SEASON_ARC_RESERVED})
            release_comfy()
            model = series['body'].get('model') or 'llama3.2:latest'
            # Exclude changing draft metadata from the checkpoint identity; all narrative input remains bound.
            checkpoint = story_checkpoint_path(id, model, context, count, minutes, existing)
            plan, corrections = generate_multistage_arc(model, context, count, minutes, existing, checkpoint)
            validate_story_draft(plan)
            updates = {'arc_draft': dict(plan, count=count, minutes=minutes, canonical_source=source, title_corrections=corrections), 'arc_quality_report': None}
            if body.get('arc_draft'):
                updates['arc_previous_draft'] = body['arc_draft']
        elif action == 'season_quality':
            draft = body.get('arc_draft')
            if not draft:
                raise ValueError('Generate a season draft first')
            count, minutes = arc_settings(body)
            validate_arc(draft, count, arc_existing(db, item))
            validate_story_draft(draft)
            inputs = quality_inputs(db, item)
            if draft.get('canonical_source') != inputs['source'] or (draft.get('count'),draft.get('minutes')) != (count,minutes):
                raise ValueError('Draft source or season settings changed; regenerate before review')
            release_comfy()
            updates = {'arc_quality_report': quality_review(inputs['model'], draft, inputs)}
        elif action == 'season_revision':
            draft = body.get('arc_draft')
            report = body.get('arc_quality_report') or {}
            if not draft:
                raise ValueError('Generate a season draft first')
            count, minutes = arc_settings(body)
            existing = arc_existing(db,item)
            validate_arc(draft,count,existing); validate_story_draft(draft)
            inputs = quality_inputs(db,item)
            if draft.get('canonical_source') != inputs['source'] or (draft.get('count'),draft.get('minutes')) != (count,minutes):
                raise ValueError('Draft source or settings changed; review current inputs')
            if report.get('engine') not in (QUALITY_ENGINE,'season_quality_v1') or report.get('draft_sha256') != quality_digest(draft) or report.get('inputs_sha256') != quality_digest(inputs):
                raise ValueError('Review current draft before revision')
            directives = body.get('arc_editorial_notes') or ''
            fingerprint = quality_digest([REVISION_ENGINE,REVISION_POLICY,id,quality_digest(draft),quality_digest(inputs),quality_digest(report),directives])
            checkpoint = DATA / 'story_revision_checkpoints' / (fingerprint+'.json')
            release_comfy()
            revised = revise_season(inputs['model'],draft,inputs,report,directives,existing,checkpoint)
            updates = {'arc_draft':revised,'arc_previous_draft':draft,'arc_quality_report':None,
                       'arc_revision_archive':{'draft':draft,'quality_report':report}}
        elif action == 'episode_script':
            inputs = episode_inputs(db, item)
            release_comfy()
            updates = {EPISODE_DRAFT_FIELD: generate_full_episode(inputs)}
        elif action == 'script':
            _, season, prior = build_context(db, item)
            if is_canonical_episode(item) and season['body'].get('arc_approved'):
                raise ValueError('Use full episode planning for an approved canonical episode; existing production is protected')
            release_comfy()
            approved_arc = season['body'].get('arc_approved') or {}
            episode_plan = next((p for p in approved_arc.get('episodes', []) if p['number'] == int(body.get('order') or 1)), None) if is_canonical_episode(item) else None
            context = dict(series=script_world_context(script_series_context(series['body'])), season={k:v for k,v in season['body'].items() if k not in SEASON_ARC_RESERVED}, episode_plan=episode_plan, previous_episodes=prior,
                           characters=[script_character_context(r) for r in characters], locations=[script_location_context(r['body']) for r in locations],
                           episode=body)
            prompt = ('Write a screenplay in the requested dialogue language. Follow established canon. '
                      'Respect the Series Bible, world rules and story boundaries as established constraints. '
                      'Do not resolve unresolved mysteries without narrative justification. '
                      'Respect character motivations, knowledge, secrets, physical and emotional states and relationships. '
                      'Character memory has an as-of point; never assume later knowledge in an earlier scene. '
                      'Unknown facts and secrets are writer context, not automatically known by other characters. '
                      'Respect approved location layout, objects, conditions and world state. Do not assume a later as-of state applies to an earlier scene; if chronology is unclear, do not invent a state change. '
                      'Treat episode_plan as proposed events, not established facts. Use the existing screenplay as source when provided. Return JSON only with keys '
                      'script, summary, canon, and shots. Each shot has title, scene, prompt, character '
                      '(exact name, or empty), location (exact name, or empty), and dialogue (one speaker). '
                      'Plan 2–4 second shots, use distinct camera angles and do not alter established identities. '
                      'Draft one scene (up to 12 shots) per request. Context: ' + json.dumps(context))
            result = request(OLLAMA, '/api/generate', {'model': series['body'].get('model') or 'llama3.2:latest',
                             'prompt': prompt, 'format': 'json', 'stream': False, 'keep_alive': 0}, timeout=600)
            generated = json.loads(result['response'])
            updates = {key: generated[key] for key in ('script', 'summary', 'canon') if key in generated}
            shots = generated.get('shots', [])
            if not isinstance(shots, list) or not shots or len(shots) > 24:
                raise ValueError('Ollama did not return a usable storyboard.')
            updates = {key: value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                       for key, value in updates.items()}
        else:
            raise ValueError('Unknown action')
        db.execute('BEGIN IMMEDIATE')
        current = get(db, id)
        if action == 'season_arc' and arc_source(db, id) != source:
            raise ValueError('Canonical episode content changed during generation; regenerate the plan.')
        if action in ('season_quality','season_revision') and quality_digest(quality_inputs(db, current)) != quality_digest(inputs):
            raise ValueError('Narrative inputs changed during quality review; run review again')
        if action == 'episode_script' and quality_digest(episode_inputs(db,current)) != quality_digest(inputs):
            raise ValueError('Episode planning inputs changed during generation')
        if current['revision'] != item['revision']:
            raise ValueError('The record changed during production. Resume to use the latest revision.')
        if action == 'episode_script' and isinstance(body.get(EPISODE_DRAFT_FIELD),dict):
            old=body[EPISODE_DRAFT_FIELD]
            episode_checkpoint_write(DATA/'episode_editorial_archive'/id/(quality_digest(old)+'.json'),old)
        db.execute('UPDATE records SET body=?, revision=revision+1 WHERE id=?',
                   (json.dumps({**body, **updates}), id))
        if action == 'script':
            offset = max((int(r['body'].get('order') or 1) for r in children(db, id, 'shot')), default=0)
            for i, shot in enumerate(shots, offset + 1):
                if not isinstance(shot, dict) or not isinstance(shot.get('prompt'), str):
                    raise ValueError('Ollama returned an invalid shot.')
                cleaned = {key: str(shot.get(key) or '') for key in ('title', 'scene', 'prompt', 'dialogue')}
                for key, group in [('character', characters), ('location', locations)]:
                    name = str(shot.get(key) or '').strip().casefold()
                    cleaned[key] = next((r['id'] for r in group if r['body'].get('title', '').casefold() == name), '')
                insert(db, id, 'shot', dict(cleaned, order=i, frames=24))
        if action == 'season_arc':
            db.commit()
            try:
                checkpoint.unlink(missing_ok=True)
            except OSError:
                pass  # Draft is already committed; leftover checkpoint is safe.


def release_comfy():
    try:
        queue_state = request(COMFY, '/queue', timeout=2)
    except OSError:
        return
    if queue_state['queue_running'] or queue_state['queue_pending']:
        raise RuntimeError('ComfyUI is still busy. Resume production after it finishes.')
    request(COMFY, '/free', {'unload_models': True, 'free_memory': True}, raw=True)


def worker(stop):
    while not stop.wait(0.35):
        with database() as db:
            job = db.execute("SELECT * FROM jobs WHERE state='queued' ORDER BY created LIMIT 1").fetchone()
            if job is None:
                continue
            if not db.execute("UPDATE jobs SET state='running' WHERE id=? AND state='queued'",
                              (job['id'],)).rowcount:
                continue
        targets = json.loads(job['targets'])
        for index in range(job['cursor'], len(targets)):
            try:
                perform(job['action'], *targets[index])
                error = ''
            except Exception as exc:
                error = getattr(exc, 'detail', str(exc)) or type(exc).__name__
            with database() as db:
                state = db.execute('SELECT state FROM jobs WHERE id=?', (job['id'],)).fetchone()[0]
                cursor = index if error else index + 1
                if state == 'cancelling':
                    state = 'cancelled'
                elif error:
                    state = 'failed'
                elif cursor == len(targets):
                    state = 'complete'
                elif state == 'pausing' or stop.is_set():
                    state = 'paused'
                db.execute('UPDATE jobs SET state=?, cursor=?, error=? WHERE id=?',
                           (state, cursor, error, job['id']))
            if state != 'running':
                break


@asynccontextmanager
async def lifespan(app):
    initialize()
    stop = Event()
    thread = Thread(target=worker, args=(stop,), daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()


app = FastAPI(title='AI Cinema Studio', lifespan=lifespan, telemetry={'tracing': False, 'metrics': False, 'logs': False})


@app.middleware('http')
async def local_only(req: Request, call_next):
    from fastapi.responses import JSONResponse
    if req.url.hostname not in ('localhost', '127.0.0.1'):
        return JSONResponse({'detail': 'Loopback only'}, status_code=403)
    origin = req.headers.get('origin')
    if origin and origin != str(req.base_url).rstrip('/'):
        return JSONResponse({'detail': 'Cross-origin access denied'}, status_code=403)
    return await call_next(req)


@app.get('/api/records')
def list_records(parent: str = '', kind: str | None = None):
    with database() as db:
        return children(db, parent, kind)


@app.post('/api/records')
def create(payload: RecordInput):
    with database() as db:
        if payload.kind not in PARENTS or (get(db, payload.parent)['kind'] if payload.parent else None) != PARENTS[payload.kind]:
            raise HTTPException(422, 'Invalid parent')
        body = {k: v for k, v in payload.body.items() if k not in BIBLE_RESERVED} if payload.kind == 'series' else payload.body
        if payload.kind == 'character':
            body = {k: v for k, v in body.items() if k not in CHARACTER_MEMORY_RESERVED}
        if payload.kind == 'location':
            body = {k: v for k, v in body.items() if k not in LOCATION_RESERVED}
        if payload.kind == 'series':
            body = {k: v for k, v in body.items() if k not in WORLD_RESERVED}
        if payload.kind == 'season':
            body = {k:v for k,v in body.items() if k not in SEASON_ARC_RESERVED}
        if payload.kind == 'episode':
            body = {k:v for k,v in body.items() if k != EPISODE_DRAFT_FIELD}
        if payload.kind == 'episode' and body.get('episode_role', '') not in ('', 'canonical', 'production_test'):
            raise HTTPException(422, 'Invalid episode role')
        return insert(db, payload.parent, payload.kind, body)


@app.put('/api/records/{id}')
def update(id: str, payload: RecordInput):
    with database() as db:
        old = get(db, id)
        body = payload.body
        if old['kind'] == 'series':
            body = {k: v for k, v in body.items() if k not in BIBLE_RESERVED}
            body.update({k: old['body'][k] for k in BIBLE_RESERVED if k in old['body']})
        if old['kind'] == 'character':
            body = {k: v for k, v in body.items() if k not in CHARACTER_MEMORY_RESERVED}
            body.update({k: old['body'][k] for k in CHARACTER_MEMORY_RESERVED if k in old['body']})
        if old['kind'] == 'location':
            body = {k: v for k, v in body.items() if k not in LOCATION_RESERVED}
            body.update({k: old['body'][k] for k in LOCATION_RESERVED if k in old['body']})
        if old['kind'] == 'series':
            body = {k: v for k, v in body.items() if k not in WORLD_RESERVED}
            body.update({k: old['body'][k] for k in WORLD_RESERVED if k in old['body']})
        if old['kind'] in ('character', 'location'):
            previous = old['body']
            if old['kind'] == 'character' and body.get('reference') and body.get('reference') != previous.get('reference'):
                try:
                    require_portrait(asset(body['reference']))
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
            references = dict.fromkeys(filter(None, [body.get('reference'), previous.get('reference'),
                                       *previous.get('references', '').splitlines()]))
            body = {**body, 'references': '\n'.join(references)}
        if old['kind'] == 'season':
            body = {k:v for k,v in body.items() if k not in SEASON_ARC_RESERVED}
            body.update({k:old['body'][k] for k in SEASON_ARC_RESERVED if k in old['body']})
        if old['kind'] == 'episode':
            body = {k:v for k,v in body.items() if k != EPISODE_DRAFT_FIELD}
            if EPISODE_DRAFT_FIELD in old['body']: body[EPISODE_DRAFT_FIELD] = old['body'][EPISODE_DRAFT_FIELD]
            if body.get('episode_role', '') not in ('', 'canonical', 'production_test'):
                raise HTTPException(422, 'Invalid episode role')
            if 'episode_role' not in body and 'episode_role' in old['body']:
                body = dict(body, episode_role=old['body']['episode_role'])
        if old['kind'] == 'shot':
            body = {k:v for k,v in body.items() if k not in ('reference_review_sha256','direction_notes')}
            if 'direction_notes' in old['body']: body['direction_notes'] = old['body']['direction_notes']
            if all((old['body'].get(k) or '') == (body.get(k) or '') for k in REFERENCE_REVIEW_FIELDS):
                body['reference_review_sha256'] = old['body'].get('reference_review_sha256','')
            else:
                body['reference_review_sha256'] = ''
            if any(old['body'].get(key) != body.get(key) for key in ('dialogue', 'character')):
                body = {**body, **{key: '' for key in ('speech', 'synced')
                                   if old['body'].get(key) == body.get(key)}}
            elif any(old['body'].get(key) != body.get(key) for key in ('video', 'speech')):
                if old['body'].get('synced') == body.get('synced'):
                    body = {**body, 'synced': ''}
            if any(old['body'].get(k) != body.get(k) for k in ('dialogue','character','speech','wan_frames','quality')):
                for k in ('speech_seconds','shot_seconds','dialogue_headroom_seconds'):
                    body.pop(k, None)
            if old['body'].get('video') != body.get('video'):
                body = {**body, 'native': '', 'native_video': '', 'last_quality': '', 'last_seed': '', 'render_seconds': '', 'last_engine': '', 'last_mode': '', 'wan_seconds': '', 'rife_seconds': ''}
        result = db.execute('UPDATE records SET body=?, revision=revision+1 WHERE id=? AND revision=?',
                            (json.dumps(body), id, payload.revision))
        if not result.rowcount:
            raise HTTPException(409, 'Record changed. Reload before saving.')
        return get(db, id)


@app.post('/api/shot/{id}/reference/approve')
def approve_shot_reference(id: str, payload: BibleApproval):
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        ensure_episode_planning_idle(db)
        old = get(db, id)
        if old['kind'] != 'shot' or not old['body'].get('direction_notes'):
            raise HTTPException(422, 'Directed shot required')
        if old['revision'] != payload.revision:
            raise HTTPException(409, 'Record changed. Refresh before approving.')
        body = dict(old['body'])
        try:
            if not body.get('reference'): raise ValueError('Save a shot-specific reference first.')
            body['reference_review_sha256'] = reference_review_digest(body)
        except (ValueError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc
        db.execute('UPDATE records SET body=?, revision=revision+1 WHERE id=?', (json.dumps(body), id))
        return get(db,id)


@app.post('/api/series/{id}/bible/approve')
def approve_bible(id: str, payload: BibleApproval):
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        old = get(db, id)
        if old['kind'] != 'series':
            raise HTTPException(422, 'Series required')
        if old['revision'] != payload.revision:
            raise HTTPException(409, 'Record changed. Reload before approving.')
        body = dict(old['body'])
        snapshot = bible_snapshot(body)
        if not snapshot['bible']:
            raise HTTPException(422, 'Save a non-empty Series Bible first.')
        if snapshot == body.get('bible_approved'):
            return old
        body.update(bible_approved=snapshot, bible_version=int(body.get('bible_version') or 0) + 1)
        db.execute('UPDATE records SET body=?, revision=revision+1 WHERE id=?', (json.dumps(body), id))
        return get(db, id)


@app.post('/api/character/{id}/memory/approve')
def approve_character_memory(id: str, payload: BibleApproval):
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        old = get(db, id)
        if old['kind'] != 'character':
            raise HTTPException(422, 'Character required')
        if old['revision'] != payload.revision:
            raise HTTPException(409, 'Record changed. Reload before approving.')
        body = dict(old['body'])
        snapshot = character_memory_snapshot(body)
        if not snapshot['memory_as_of'] or not any(snapshot[k] for k in CHARACTER_MEMORY_FIELDS if k != 'memory_as_of'):
            raise HTTPException(422, 'Save an as-of point and character memory first.')
        if snapshot == body.get('memory_approved'):
            return old
        body.update(memory_approved=snapshot, memory_version=int(body.get('memory_version') or 0) + 1)
        db.execute('UPDATE records SET body=?, revision=revision+1 WHERE id=?', (json.dumps(body), id))
        return get(db, id)


@app.post('/api/location/{id}/location/approve')
def approve_location(id: str, payload: BibleApproval):
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        old = get(db, id)
        if old['kind'] != 'location':
            raise HTTPException(422, 'Invalid record kind')
        if old['revision'] != payload.revision:
            raise HTTPException(409, 'Record changed. Reload before approving.')
        body = dict(old['body'])
        snapshot = location_snapshot(body)
        if not snapshot['memory_as_of'] or not any(snapshot[k] for k in LOCATION_FIELDS if k != 'memory_as_of'):
            raise HTTPException(422, 'Save an as-of point and memory first.')
        if snapshot == body.get('location_approved'):
            return old
        body.update(location_approved=snapshot, location_version=int(body.get('location_version') or 0) + 1)
        db.execute('UPDATE records SET body=?, revision=revision+1 WHERE id=?', (json.dumps(body), id))
        return get(db, id)


@app.post('/api/series/{id}/world/approve')
def approve_world(id: str, payload: BibleApproval):
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        old = get(db, id)
        if old['kind'] != 'series':
            raise HTTPException(422, 'Invalid record kind')
        if old['revision'] != payload.revision:
            raise HTTPException(409, 'Record changed. Reload before approving.')
        body = dict(old['body'])
        snapshot = world_snapshot(body)
        if not snapshot['world_as_of'] or not any(snapshot[k] for k in WORLD_FIELDS if k != 'world_as_of'):
            raise HTTPException(422, 'Save an as-of point and memory first.')
        if snapshot == body.get('world_approved'):
            return old
        body.update(world_approved=snapshot, world_version=int(body.get('world_version') or 0) + 1)
        db.execute('UPDATE records SET body=?, revision=revision+1 WHERE id=?', (json.dumps(body), id))
        return get(db, id)


class EditorialImport(BaseModel):
    revision: int
    source_sha256: str
    plan: dict


def clean_editorial_plan(plan, count, minutes, existing, source, original):
    if set(plan) != {'season_arc','foundation','beat_map','episodes'}:
        raise ValueError('Editorial JSON must contain only season_arc, foundation, beat_map and episodes')
    clean = validate_arc(plan,count,existing)
    if len(clean['season_arc'])>12000:
        raise ValueError('Season arc too long')
    if not isinstance(plan['foundation'],dict):
        raise ValueError('Invalid foundation')
    foundation = story_text_fields(plan['foundation'],FOUNDATION_FIELDS)
    beats = validate_beat_map({'beats':plan['beat_map']},count)
    draft = dict(clean,foundation=foundation,beat_map=beats,count=count,minutes=minutes,
        canonical_source=source,story_engine=STORY_ENGINE, title_corrections=[],
        revision_engine='editorial_import_v1',revision_source_sha256=quality_digest(original),
        episode_reviews=[{'number':i,'attempts':0,'model_review_issues':[], 'revision_audit':{'verdict':'uncertain','assessment':'Editorial import; independent quality and human review required.','defects':[]}} for i in range(1,count+1)])
    validate_story_draft(draft)
    return draft


@app.get('/api/season/{id}/arc/import-source')
def editorial_import_source(id: str):
    with database() as db:
        row=get(db,id)
        if row['kind']!='season' or not row['body'].get('arc_draft'):
            raise HTTPException(422,'No season draft')
        return {'revision':row['revision'],'source_sha256':quality_digest(row['body']['arc_draft'])}


@app.post('/api/season/{id}/arc/import')
def import_season_arc(id: str, payload: EditorialImport):
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        row=get(db,id)
        if row['kind']!='season' or row['revision']!=payload.revision:
            raise HTTPException(409,'Season changed; refresh before import')
        if db.execute("SELECT 1 FROM jobs WHERE state IN ('queued','running','pausing','cancelling') LIMIT 1").fetchone():
            raise HTTPException(409,'Production Queue is busy')
        body=row['body']; original=body.get('arc_draft')
        if not original or quality_digest(original)!=payload.source_sha256:
            raise HTTPException(409,'Source draft changed; export again')
        try:
            count,minutes=arc_settings(body); source=arc_source(db,id); existing=arc_existing(db,row)
            if original.get('canonical_source')!=source or (original.get('count'),original.get('minutes'))!=(count,minutes):
                raise ValueError('Canonical source or settings changed; import cannot proceed')
            draft=clean_editorial_plan(payload.plan,count,minutes,existing,source,original)
        except (ValueError,TypeError,KeyError) as exc:
            raise HTTPException(422,str(exc)) from exc
        body=dict(body,arc_previous_draft=original,arc_revision_archive={'draft':original,'quality_report':body.get('arc_quality_report')},arc_draft=draft,arc_quality_report=None)
        db.execute('UPDATE records SET body=?, revision=revision+1 WHERE id=?',(json.dumps(body),id))
        return get(db,id)


@app.post('/api/season/{id}/arc/approve')
def approve_season_arc(id: str, payload: BibleApproval):
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        row = get(db, id)
        if row['kind'] != 'season' or row['revision'] != payload.revision:
            raise HTTPException(409, 'Season changed. Refresh before approval.')
        body = row['body']
        draft = body.get('arc_draft')
        if not draft:
            raise HTTPException(422, 'Generate a draft first')
        try:
            count, minutes = arc_settings(body)
            if (count, minutes) != (draft['count'], draft['minutes']):
                raise ValueError('Settings changed; regenerate draft')
            existing = arc_existing(db, row)
            if any(n > count for n in existing):
                raise ValueError('Plan cannot omit existing episodes')
            if draft.get('canonical_source') != arc_source(db, id):
                raise ValueError('Canonical episode content or classification changed; regenerate draft')
            validate_arc(draft, count, existing)
            validate_story_draft(draft)
            if any(r.get('revision_audit',{}).get('verdict')=='fail' for r in draft.get('episode_reviews',[])):
                raise ValueError('Unresolved revision audit defects; revise or import an editorial correction before approval')
            report = body.get('arc_quality_report') or {}
            if report.get('engine') != QUALITY_ENGINE or report.get('draft_sha256') != quality_digest(draft) or report.get('inputs_sha256') != quality_digest(quality_inputs(db, row)):
                raise ValueError('Run quality review for the current draft and narrative inputs before approval')
            if report.get('status') != 'human_review_required' or report.get('issues') != []:
                raise ValueError('Quality review found material issues; revise before approval')
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if body.get('arc_approved') == draft:
            return row
        body = dict(body, arc_approved=draft, arc_version=int(body.get('arc_version') or 0)+1)
        db.execute('UPDATE records SET body=?, revision=revision+1 WHERE id=?', (json.dumps(body), id))
        return get(db, id)


def ensure_episode_planning_idle(db):
    if db.execute("SELECT 1 FROM jobs WHERE state IN ('queued','running','pausing','cancelling') LIMIT 1").fetchone():
        raise HTTPException(409,'Production Queue is busy')


@app.post('/api/season/{id}/episode/next')
def create_next_planned_episode(id: str, payload: BibleApproval):
    with database() as db:
        db.execute('BEGIN IMMEDIATE'); ensure_episode_planning_idle(db)
        season=get(db,id)
        if season['kind']!='season' or season['revision']!=payload.revision: raise HTTPException(409,'Refresh season first')
        arc=season['body'].get('arc_approved') or {}
        if not season['body'].get('arc_version'): raise HTTPException(422,'Approve season first')
        existing=arc_existing(db,season)
        count, minutes = arc_settings(season['body'])
        if (arc.get('count'),arc.get('minutes')) != (count,minutes): raise HTTPException(422,'Season settings differ from approved plan')
        for ep in sorted(arc.get('episodes',[]),key=lambda p:p['number']):
            if ep['number'] not in existing:
                created=insert(db,id,'episode',dict(title=ep['title'],order=ep['number'],episode_role='canonical'))
                db.execute('UPDATE records SET revision=revision+1 WHERE id=?',(id,))
                return created
        raise HTTPException(409,'All approved episode records already exist')


class EpisodeEditorialImport(BaseModel):
    revision: int
    source_sha256: str
    outline: list
    raw_scenes: list


def clean_episode_editorial(inputs, outline_value, raw):
    counts=episode_scene_counts(inputs['minutes'])
    outline=validate_episode_outline({'scenes':outline_value},counts)
    if len(raw)!=len(counts): raise ValueError('Incomplete editorial scenes')
    shots=[]
    for i,scene in enumerate(raw):
        shots.extend(validate_full_scene({'shots':scene},counts[i],inputs,outline[i],shots))
    return dict(engine=EPISODE_ENGINE,inputs_sha256=quality_digest(inputs),arc_version=inputs['arc_version'],
        target_seconds=inputs['minutes']*60,planned_frames=len(shots)*EPISODE_SHOT_FRAMES,
        outline=outline,raw_scenes=raw,shots=[dict(sh,order=i+1) for i,sh in enumerate(shots)],
        editorial_source='human_review_required',editorial_findings=screenplay_review(raw))


@app.get('/api/episode/{id}/script/source')
def episode_script_source(id: str):
    with database() as db:
        item=get(db,id)
        original=item['body'].get(EPISODE_DRAFT_FIELD)
        if item['kind']!='episode' or not isinstance(original,dict): raise HTTPException(404,'Saved episode draft not found')
        return {'episode_id':id,'revision':item['revision'],'source_sha256':quality_digest(original),'draft':original}


@app.post('/api/episode/{id}/script/import')
def import_episode_script(id: str, payload: EpisodeEditorialImport):
    with database() as db:
        db.execute('BEGIN IMMEDIATE'); ensure_episode_planning_idle(db)
        item=get(db,id)
        if item['kind']!='episode' or item['revision']!=payload.revision:
            raise HTTPException(409,'Refresh episode before import')
        original=item['body'].get(EPISODE_DRAFT_FIELD)
        if not isinstance(original,dict) or quality_digest(original)!=payload.source_sha256:
            raise HTTPException(409,'Source draft changed; export again')
        try:
            inputs=episode_inputs(db,item)
            if original.get('inputs_sha256')!=quality_digest(inputs):
                raise ValueError('Episode inputs changed; editorial import requires the original context')
            draft=clean_episode_editorial(inputs,payload.outline,payload.raw_scenes)
        except (ValueError,TypeError,KeyError) as exc:
            raise HTTPException(422,str(exc)) from exc
        # Content-addressed backup; kept outside the episode body and its input fingerprint.
        archive=DATA/'episode_editorial_archive'/id/(payload.source_sha256+'.json')
        episode_checkpoint_write(archive,original)
        body=dict(item['body'],**{EPISODE_DRAFT_FIELD:draft})
        db.execute('UPDATE records SET body=?, revision=revision+1 WHERE id=?',(json.dumps(body),id))
        return get(db,id)


@app.get('/api/episode/{id}/script/direction')
def episode_direction(id: str):
    with database() as db:
        item=get(db,id)
        try:
            inputs=episode_inputs(db,item); draft=item['body'].get(EPISODE_DRAFT_FIELD)
            if not isinstance(draft,dict) or draft.get('inputs_sha256')!=quality_digest(inputs): raise ValueError('Draft missing or inputs changed')
            plan=cinematic_direction(draft)
            return dict(plan,revision=item['revision'],direction_sha256=quality_digest(plan))
        except (ValueError,TypeError,KeyError) as exc: raise HTTPException(422,str(exc)) from exc


class EpisodeApply(BaseModel):
    revision: int
    quality: str = 'wan_high'
    direction_sha256: str | None = None


@app.post('/api/episode/{id}/script/apply')
def apply_episode_script(id: str, payload: EpisodeApply):
    with database() as db:
        db.execute('BEGIN IMMEDIATE'); ensure_episode_planning_idle(db)
        item=get(db,id)
        if item['revision']!=payload.revision: raise HTTPException(409,'Refresh episode first')
        try: return apply_full_episode_draft(db,item,payload.quality,payload.direction_sha256)
        except ValueError as exc: raise HTTPException(422,str(exc)) from exc


def episode_readiness(db, episode):
    shots=children(db,episode['id'],'shot')
    series=chain(db,episode)
    result=[]; counts={'shots':len(shots),'reference_missing':0,'reference_pending':0,'voice_missing':0,'video_missing':0,'sync_missing':0,'invalid_media':0,'ready':0}
    def exists(name):
        try: return bool(name and asset(name).stat().st_size>0)
        except (ValueError,OSError): return False
    for shot in shots:
        b=shot['body']; issues=[]; speaking=bool(str(b.get('dialogue') or '').strip())
        if b.get('direction_notes'):
            if not exists(b.get('reference')): issues.append('reference_missing')
            else:
                try: approved=reference_reviewed(b)
                except (ValueError,OSError): approved=False
                if not approved: issues.append('reference_pending')
        if speaking and not exists(b.get('speech')): issues.append('voice_missing')
        if not exists(b.get('video')): issues.append('video_missing')
        if speaking and not exists(b.get('synced')): issues.append('sync_missing')
        if 'video_missing' not in issues and (not speaking or 'sync_missing' not in issues):
            try:
                source=asset(b['synced'] if speaking else b['video'])
                stream,length=probe(source)
                if (stream.get('width'),stream.get('height'))!=(832,480) or stream.get('avg_frame_rate')!='24/1': raise ValueError('Unsupported AI delivery source')
                if speaking:
                    audio,_=probe(source,'audio')
                    if abs(float(audio.get('duration') or length)-float(stream.get('duration') or length))>.05: raise ValueError('Source A/V duration mismatch')
                if b.get('direction_notes') and (b.get('quality') or series['body'].get('quality'))=='wan_optimized' and int(stream.get('nb_frames') or 0)!=121: raise ValueError('Expected 121 frames')
            except (ValueError,OSError,RuntimeError,KeyError,TypeError): issues.append('invalid_media')
        for issue in issues: counts[issue]+=1
        if not issues: counts['ready']+=1
        result.append({'id':shot['id'],'order':b.get('order'),'title':b.get('title'),'issues':issues,'video':b.get('video',''),'synced':b.get('synced','')})
    return {'episode_id':episode['id'],'revision':episode['revision'],'counts':counts,'ready_for_ai_export':bool(shots) and counts['ready']==len(shots) and tuple(int(series['body'].get(k) or v) for k,v in [('width',1920),('height',1080),('fps',24)])==(1920,1080,24),'visual_quality_verified':False,'shots':result}


@app.get('/api/episode/{id}/readiness')
def readiness(id: str):
    with database() as db:
        episode=get(db,id)
        if episode['kind']!='episode': raise HTTPException(422,'Episode required')
        return episode_readiness(db,episode)


@app.get('/api/jobs')
def jobs():
    with database() as db:
        result = []
        for row in db.execute('SELECT * FROM jobs ORDER BY created DESC'):
            job = dict(row)
            targets = json.loads(job['targets'])
            current = get(db, targets[min(job['cursor'], len(targets) - 1)][0])
            episode = get(db, current['parent']) if current['kind'] == 'shot' else current
            project = chain(db, current)
            job['label'] = ' / '.join(str(record['body'].get('title') or 'Untitled')
                                      for record in ([project, episode, current]
                                                     if episode is not current else [project, current]))
            result.append(job)
        return result


@app.post('/api/jobs')
def queue(payload: JobInput):
    valid = {'season_revision': ('season',), 'season_quality': ('season',), 'season_arc': ('season',), 'script': ('episode',), 'episode_script': ('episode',), 'video': ('shot', 'episode'), 'voice': ('shot',), 'lipsync': ('shot',),
             'reference': ('character', 'location'), 'scene_reference': ('shot',), 'export': ('episode',), 'export_ai': ('episode',), 'audio': ('episode',)}
    targets = []
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        if payload.action == 'episode_script': ensure_episode_planning_idle(db)
        for id in dict.fromkeys(payload.ids):
            item = get(db, id)
            if item['kind'] not in valid.get(payload.action, ()):
                raise HTTPException(422, 'Invalid production target')
            if payload.action == 'episode_script':
                try: episode_inputs(db,item)
                except ValueError as exc: raise HTTPException(422,str(exc)) from exc
            if payload.action == 'video' and item['kind'] == 'episode':
                shots = children(db, id, 'shot')
                missing = [s for s in shots if s['body'].get('direction_notes') and not reference_reviewed(s['body']) and (payload.force or not s['body'].get('video'))]
                if missing:
                    raise HTTPException(422, f'{len(missing)} directed shots require reviewed shot-specific references before episode video production.')
                targets.extend(shot['id'] for shot in shots)
            else:
                if payload.action == 'video' and item['body'].get('direction_notes') and (payload.force or not item['body'].get('video')) and not reference_reviewed(item['body']):
                    raise HTTPException(422, 'Approve the saved shot-specific reference before rendering.')
                targets.append(id)
        if not targets:
            raise HTTPException(422, 'Add at least one shot before queuing production.')
        id = uuid4().hex
        db.execute('INSERT INTO jobs (id,action,state,targets,created) VALUES (?,?,?,?,?)',
                   (id, payload.action, 'queued', json.dumps([[key, payload.force] for key in
                    dict.fromkeys(targets)]), time.time()))
    return {'id': id}


@app.post('/api/jobs/{id}/{command}')
def job_control(id: str, command: str):
    transitions = {'pause': {'running': 'pausing', 'queued': 'paused'},
                   'resume': {'paused': 'queued', 'failed': 'queued'},
                   'cancel': {'running': 'cancelling', 'pausing': 'cancelling',
                              'paused': 'cancelled', 'queued': 'cancelled', 'failed': 'cancelled'}}
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT state FROM jobs WHERE id=?', (id,)).fetchone()
        state = transitions.get(command, {}).get(row['state']) if row else None
        if not state:
            raise HTTPException(409, 'This job does not support that transition.')
        db.execute('UPDATE jobs SET state=? WHERE id=?', (state, id))
    return {'state': state}


@app.post('/api/upload/{extension}')
async def upload(extension: str, req: Request):
    if extension not in ('png', 'jpg', 'jpeg', 'webp', 'mp4', 'mov', 'wav', 'mp3', 'm4a', 'flac'):
        raise HTTPException(422, 'Unsupported media format.')
    temp = DATA / f'upload-{uuid4().hex}.{extension}'
    try:
        size = 0
        with temp.open('wb') as output:
            async for chunk in req.stream():
                size += len(chunk)
                if size > 500_000_000:
                    raise HTTPException(413, 'Upload limit is 500 MB.')
                output.write(chunk)
        if not size:
            raise HTTPException(422, 'Empty file.')
        if extension in ('mp4', 'mov'):
            probe(temp)
        elif extension in ('wav', 'mp3', 'm4a', 'flac'):
            probe(temp, 'audio')
        return {'name': publish(temp, '.' + extension)}
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(422, str(exc)) from exc
    finally:
        temp.unlink(missing_ok=True)


@app.get('/api/status')
def status():
    results = {}
    for name, endpoint, route in [('comfy', COMFY, '/system_stats'), ('ollama', OLLAMA, '/api/tags')]:
        try:
            value = request(endpoint, route, timeout=2)
            results[name] = {'online': True, 'models': [m['name'] for m in value.get('models', [])]}
        except Exception:
            results[name] = {'online': False}
    results['voices'] = ['af_heart', 'am_michael']
    results['lipSync'] = ('MuseTalk 1.5 · local CUDA · single visible speaker'
                          if lipsync_available() else 'Import a synchronized clip with its dialogue audio.')
    return results


app.mount('/media', StaticFiles(directory=MEDIA), name='media')
app.mount('/', StaticFiles(directory=ROOT / 'dist', html=True, check_dir=False), name='frontend')

