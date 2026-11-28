"""Local terminal image drops and private copies for durable delivery."""

import os
import shlex
import shutil
import stat
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit


SIGNATURES = {
    '.png': (b'\x89PNG\r\n\x1a\n',),
    '.jpg': (b'\xff\xd8\xff',),
    '.jpeg': (b'\xff\xd8\xff',),
    '.gif': (b'GIF87a', b'GIF89a'),
    '.webp': (b'RIFF',),
}


def drop_paths(text):
    """Recognize only complete lists of local absolute image paths."""
    if not text.lstrip().startswith(('/', "'", '"', 'file://')):
        return []
    try:
        words = shlex.split(text)
    except ValueError:
        return []
    paths = []
    for word in words:
        if word.startswith('file://'):
            try:
                uri = urlsplit(word)
            except ValueError:
                return []
            if uri.netloc.lower() not in ('', 'localhost') or uri.query or uri.fragment:
                return []
            word = unquote(uri.path)
        path = Path(word)
        if not path.is_absolute() or path.suffix.lower() not in SIGNATURES or '\0' in word:
            return []
        paths.append(path)
    return paths


def stage(root, paths):
    if not paths:
        return []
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
                header = src.read(12)
                suffix = path.suffix.lower()
                if not header.startswith(SIGNATURES.get(suffix, ())) or (suffix == '.webp' and header[8:12] != b'WEBP'):
                    raise ValueError(f'Unrecognized image format: {path.name}')
                dest = batch / (str(index) + suffix)
                with dest.open('xb') as out:
                    out.write(header)
                    shutil.copyfileobj(src, out)
                refs.append({'name': path.name, 'path': str(dest.relative_to(root))})
    except Exception:
        shutil.rmtree(batch)
        raise
    return refs


def transcript(text, refs):
    return '\n'.join(part for part in [text, *('Image: ' + ref['name'] for ref in refs)] if part)
