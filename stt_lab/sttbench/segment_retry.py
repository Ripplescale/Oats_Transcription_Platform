"""Read one committed source window and return an offline transcription preview."""
from contextlib import ExitStack
import math
from pathlib import Path, PurePosixPath
import wave
from zipfile import ZipFile

from sttbench import local_worker as worker


def source_rows(session, track, start, end, scratch):
    chunks, finalized, _, _ = worker.journal_snapshot(session)
    if not finalized or track not in worker.TRACKS:
        raise ValueError('A finalized capture and its original track are required')
    selected = [row for row in chunks[track]
                if row['start_seconds'] < end and row['end_seconds'] > start]
    if not selected:
        raise ValueError('No saved audio covers this segment on its source track')
    # Only overlapping WAVs are copied. Archive names are never extraction paths.
    # materialize() checks each copied WAV against its journal SHA and PCM header.
    total = 0
    copied = []
    with ExitStack() as handles:
        archive = None
        for index, row in enumerate(selected):
            name = row['file']
            relative = PurePosixPath(name)
            if not relative.parts or relative.is_absolute() or '..' in relative.parts or '\\' in name or ':' in name:
                raise ValueError('Invalid committed audio path')
            try:
                source = worker.contained(session, name)
            except FileNotFoundError:
                if archive is None:
                    archive = handles.enter_context(ZipFile(worker.contained(session, 'source-chunks.zip')))
                member = archive.getinfo(name)
                size = member.file_size
                stream = archive.open(member)
            else:
                size = source.stat().st_size
                stream = source.open('rb')
            with stream:
                total += size
                if size <= 0 or total > 64 * 1024 * 1024:
                    raise ValueError('Committed audio exceeds the preview limit')
                data = stream.read(size + 1)
            if len(data) != size:
                raise ValueError('Committed audio changed while reading')
            target = scratch / f'source-{index}.wav'
            target.write_bytes(data)
            copied.append({**row, 'file': target.name})
    return copied


def decode_parts(spec, audio_path, runtime, infer):
    import numpy as np

    with wave.open(str(audio_path), 'rb') as wav:
        samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2')
    # Cut long rows at quiet frames near evenly spaced boundaries. A short
    # utterance receives silence on either side to change the acoustic context
    # without sampling adjacent text or the other track.
    count = min(4, max(1, math.ceil(len(samples) / (8 * 16000))))
    cuts = [0]
    for index in range(1, count):
        nominal = round(len(samples) * index / count)
        centers = range(nominal - 16000, nominal + 16000 + 1, 320)
        def energy(center):
            frame = samples[center-320:center+320].astype('float64')
            return float(np.square(frame).mean()), abs(center - nominal)
        cuts.append(min(centers, key=energy))
    cuts.append(len(samples))
    texts = []
    for index, (left, right) in enumerate(zip(cuts, cuts[1:])):
        target = audio_path.with_name(f'piece-{index}.wav')
        with wave.open(str(target), 'wb') as wav:
            wav.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
            wav.writeframes(b'\0' * 6400 + samples[left:right].tobytes() + b'\0' * 6400)
        result = infer(spec, target, runtime)
        if result['status'] != 'ok':
            raise RuntimeError('The pinned model could not decode this part')
        text = result.get('text', '').strip()
        if text:
            texts.append(text)
    separator = '' if spec.get('decoding', {}).get('language') in {'zh', 'ja'} else ' '
    return {'status': 'ok', 'text': separator.join(texts)}


def preview(config_path, request_path, infer=worker.transcribe):
    worker.disable_network()
    request = worker.read_json(request_path)
    config = worker.read_json(config_path)
    start, end = request['start_seconds'], request['end_seconds']
    if not all(type(v) in (int, float) and math.isfinite(v) for v in (start, end)):
        raise ValueError('Invalid segment bounds')
    if start < 0 or not 0 < end-start <= 30 or round(end*16000) <= round(start*16000):
        raise ValueError('Invalid segment bounds')
    scratch = request_path.parent
    rows = source_rows(Path(request['session_dir']), request['source_track'], start, end, scratch)
    spec, options = worker.job_model(config, request)
    def recognize(model, audio, runtime):
        return decode_parts(model, audio, runtime, infer)
    result, _ = worker._recognize_window(spec, options, scratch, rows, start, end,
                                         scratch / 'selected.wav', recognize,
                                         config.get('speech_gate'), worker.assess_window)
    if result['status'] != 'ok':
        raise RuntimeError('The local speech model could not produce a preview')
    worker.write_json(scratch / 'preview.json', {'text': result.get('text', '').strip()})
