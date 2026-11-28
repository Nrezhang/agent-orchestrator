"""Local terminal image drops and private copies for durable delivery."""

import io
import os
import re
import shlex
import shutil
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .store import dumps


FORMATS = {'.png': 'PNG', '.jpg': 'JPEG', '.jpeg': 'JPEG', '.gif': 'GIF', '.webp': 'WEBP'}


def drop_paths(text):
    """Recognize only complete lists of local absolute image paths."""
    if not text.lstrip().startswith(('/', "'", '"', 'file://')):
        return []
    stream = io.StringIO(text)
    lexer = shlex.shlex(stream, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ''
    token = re.compile(r'[^ \t\r\n]+')
    paths = []
    while match := token.search(text, stream.tell()):
        if match.group().startswith('file://'):
            # A bare URI has its own escaping. Apostrophes are filename characters.
            word = match.group()
            stream.seek(match.end())
        else:
            try:
                word = lexer.get_token()
            except ValueError:
                return []
        if word.startswith('file://'):
            try:
                uri = urlsplit(word)
                word = unquote(uri.path, errors='strict')
            except ValueError:
                return []
            if uri.netloc.lower() not in ('', 'localhost') or uri.query or uri.fragment:
                return []
        path = Path(word)
        if not path.is_absolute() or path.suffix.lower() not in FORMATS or '\0' in word:
            return []
        paths.append(path)
    return paths


@contextmanager
def stage(store, paths):
    if not paths:
        yield []
        return
    from PIL import Image, ImageSequence

    root = store.root
    folder = root / 'attachments'
    folder.mkdir(mode=0o700, exist_ok=True)
    batch = Path(tempfile.mkdtemp(dir=folder))
    refs = []
    try:
        for index, path in enumerate(paths):
            path = Path(path)
            # Nonblocking open lets us reject a FIFO without waiting for a writer.
            with open(path, 'rb', opener=lambda p, flags: os.open(p, flags | os.O_NONBLOCK)) as src:
                if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                    raise ValueError(f'Expected a regular image file: {path.name}')
                suffix = path.suffix.lower()
                if suffix not in FORMATS:
                    raise ValueError(f'Unrecognized image format: {path.name}')
                dest = batch / (str(index) + suffix)
                with dest.open('xb') as out:
                    shutil.copyfileobj(src, out)
                try:
                    with Image.open(dest, formats=[FORMATS[suffix]]) as image:
                        image.verify()
                    # verify() checks container integrity; load() also checks pixel data.
                    with Image.open(dest, formats=[FORMATS[suffix]]) as image:
                        for frame in ImageSequence.Iterator(image):
                            frame.load()
                except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError) as exc:
                    raise ValueError(f'Invalid or incomplete image: {path.name}') from exc
                refs.append({'name': path.name, 'path': str(dest.relative_to(root))})
    except Exception:
        shutil.rmtree(batch)
        raise
    try:
        yield refs
    except Exception:
        # A failed launch can still have a durable run or queue entry owning the batch.
        encoded = dumps(refs)
        if not store.rows('SELECT 1 FROM runs WHERE attachments=? UNION ALL SELECT 1 FROM lead_queue WHERE attachments=? LIMIT 1',
                          (encoded, encoded)):
            shutil.rmtree(batch)
        raise


def transcript(text, refs):
    return '\n'.join(part for part in [text, *('Image: ' + ref['name'] for ref in refs)] if part)
