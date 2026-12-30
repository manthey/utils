#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "huggingface_hub",
#     "tqdm",
# ]
# ///
#
# apt-get update && apt-get install curl git cmake -y
# curl -LsSf https://astral.sh/uv/install.sh | sh
# source $HOME/.local/bin/env
# uv run /tmp/hf_to_ollama.py --work-dir /tmp/work https://hf.co/...
"""Import a Hugging Face model into Ollama.

Given a Hugging Face model (URL or ``owner/name``), download what is needed,
convert and quantize it when the repo has no GGUF files, and ``ollama create``
the result.  Two kinds of repo are handled:

* GGUF repos (for instance bartowski's): the requested quant is downloaded,
  including split (chunked) files that ``ollama pull hf.co/...`` refuses, plus
  the vision projector (``mmproj``) when the repo has one.  Split files are
  imported directly when Ollama is new enough (0.35.0+) and merged with
  ``llama-gguf-split`` otherwise.
* Safetensors repos: the weights are converted with llama.cpp's
  ``convert_hf_to_gguf.py`` (text model, plus the vision projector when the
  model has one), quantized with ``llama-quantize`` (Q4_K_M by default), and
  imported together with the projector.

llama.cpp is cloned and built (CPU only; nothing here needs a GPU) into a cache
directory the first time it is needed.  The build is pinned to the llama.cpp
release the installed Ollama bundles, so the produced GGUF never uses anything
newer than Ollama's runner understands.  No importance matrix is used.
"""

import argparse
import collections
import fnmatch
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

from tqdm import tqdm

LLAMA_CPP_REPO = 'https://github.com/ggml-org/llama.cpp'
TORCH_CPU_INDEX = 'https://download.pytorch.org/whl/cpu'
# quantization_config.quant_method values convert_hf_to_gguf.py can dequantize
# (its dequant_model); bitsandbytes, for instance, is not among them.
DEQUANT_METHODS = {'bitnet', 'fp8', 'mxfp8', 'bsgemm-moe', 'gptq', 'compressed-tensors',
                   'modelopt', 'modelopt_mixed'}
OLLAMA_SPLIT_GGUF_MIN_VERSION = (0, 35, 0)
# Quant types bartowski publishes as "<base>_L": the base type with the
# embedding and output tensors kept at Q8_0.
QUANT_RE = re.compile(
    r'[-_.]((?:I?Q\d[A-Z0-9_]*|BF16|F16|F32|MXFP4[A-Z0-9_]*|UD-[A-Z0-9_]+))'
    r'(?:-(\d{5})-of-(\d{5}))?\.gguf$', re.I)
SPLIT_RE = re.compile(r'^(.*)-(\d{5})-of-(\d{5})\.gguf$', re.I)
# Files in a GGUF repo that are never the model itself.
NOT_MODEL_RE = re.compile(r'(^|/)(mmproj|imatrix)', re.I)
VISION_CONFIG_KEYS = ('vision_config', 'vision_encoder', 'image_token_id', 'vision_tower')
VISION_ARCH_RE = re.compile(r'(VL|Vision|Llava|Idefics|Pixtral|Mllama|Omni|Gemma3|Mistral3)', re.I)


def log(msg):
    tqdm.write(msg, file=sys.stderr)


def fail(msg, code=1):
    log('error: ' + msg)
    sys.exit(code)


def human(nbytes):
    for unit in ('B', 'kB', 'MB', 'GB', 'TB'):
        if abs(nbytes) < 1000 or unit == 'TB':
            return f'{nbytes:.1f} {unit}' if unit != 'B' else f'{nbytes} B'
        nbytes /= 1000


def parse_model_ref(ref):
    """Turn a Hugging Face URL, ``hf.co/owner/name[:quant]`` or ``owner/name``
    into ``(repo_id, quant, revision)``.  quant and revision are None when not
    given in the reference.
    """
    ref = ref.strip()
    ref = re.sub(r'^https?://', '', ref)
    ref = re.sub(r'^(www\.)?(huggingface\.co|hf\.co)/', '', ref)
    parts = [p for p in ref.split('/') if p]
    if len(parts) < 2:
        fail(f'cannot parse model reference {ref!r}; expected owner/name')
    owner, name = parts[0], parts[1]
    revision = None
    if len(parts) >= 4 and parts[2] in ('tree', 'blob', 'resolve'):
        revision = parts[3]
    quant = None
    if ':' in name:
        name, quant = name.split(':', 1)
    return f'{owner}/{name}', quant, revision


def version_tuple(text):
    m = re.search(r'(\d+)\.(\d+)\.(\d+)', text or '')
    return tuple(int(v) for v in m.groups()) if m else None


def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={'User-Agent': 'hf_to_ollama'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode('utf-8')


class PhaseBars:
    """Progress bars for one subprocess: a fresh bar for each named phase,
    closed when the next phase starts.
    """

    def __init__(self):
        self.bar = None
        self.phase = None

    def get(self, phase, total=None, unit=''):
        if phase != self.phase:
            self.close()
            self.bar = tqdm(desc=phase, total=total, unit=unit, dynamic_ncols=True)
            self.phase = phase
        return self.bar

    def advance_to(self, phase, n, total=None):
        """Move the phase's bar to position n through update(), which keeps
        tqdm's rate and remaining-time estimates right.
        """
        bar = self.get(phase, total)
        if n > bar.n:
            bar.update(n - bar.n)

    def close(self, finished=False):
        if self.bar is not None:
            if finished and self.bar.total:
                self.bar.n = self.bar.total
                self.bar.refresh()
            self.bar.close()
        self.bar = None
        self.phase = None


class Runner:
    """Run subprocesses, optionally driving progress bars from their output."""

    def __init__(self, verbose=False, dry_run=False):
        self.verbose = verbose
        self.dry_run = dry_run

    def run(self, cmd, cwd=None, progress=None, env=None, show_tail=True):
        """Run cmd.  progress is a callable taking (line, bars) that updates a
        PhaseBars from each output line; when it is None a line counter is
        shown.  Raises on a non-zero exit after printing the last lines of
        output.
        """
        log('+ ' + ' '.join(str(c) for c in cmd))
        if self.dry_run:
            return
        if progress is None and self.verbose:
            subprocess.run([str(c) for c in cmd], cwd=cwd, env=env, check=True)
            return
        proc = subprocess.Popen(
            [str(c) for c in cmd], cwd=cwd, env=env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, errors='replace')
        tail = collections.deque(maxlen=40)
        bars = PhaseBars()
        if progress is None:
            bars.get(os.path.basename(str(cmd[0])), unit=' lines')
        buf = []
        try:
            while True:
                ch = proc.stdout.read(1)
                if not ch:
                    break
                if ch in '\r\n':
                    line = ''.join(buf)
                    buf = []
                    if not line.strip():
                        continue
                    tail.append(line)
                    if self.verbose:
                        tqdm.write(line, file=sys.stderr)
                    if progress is not None:
                        progress(line, bars)
                    else:
                        bars.bar.update(1)
                else:
                    buf.append(ch)
            proc.wait()
        finally:
            bars.close(finished=proc.returncode == 0)
        if proc.returncode != 0:
            if not self.verbose and show_tail:
                log('--- last output lines ---')
                for line in tail:
                    log(line)
            raise subprocess.CalledProcessError(proc.returncode, cmd, output='\n'.join(tail))

    def capture(self, cmd, cwd=None, check=True):
        log('+ ' + ' '.join(str(c) for c in cmd))
        return subprocess.run([str(c) for c in cmd], cwd=cwd, check=check,
                              capture_output=True, text=True)


class Ollama:
    def __init__(self, runner, binary='ollama'):
        self.runner = runner
        self.binary = binary
        self._version = None

    def version(self):
        if self._version is None:
            try:
                res = self.runner.capture([self.binary, '--version'], check=False)
                self._version = version_tuple(res.stdout + res.stderr) or ()
            except FileNotFoundError:
                self._version = ()
        return self._version

    def supports_split_gguf(self):
        return bool(self.version()) and self.version() >= OLLAMA_SPLIT_GGUF_MIN_VERSION

    def create(self, name, modelfile, cwd):
        self.runner.run([self.binary, 'create', name, '-f', modelfile], cwd=cwd)

    def show(self, name):
        res = self.runner.capture([self.binary, 'show', name], check=False)
        return res.stdout + res.stderr


class LlamaCpp:
    """A llama.cpp checkout with llama-quantize and llama-gguf-split built."""

    def __init__(self, runner, args, ollama):
        self.runner = runner
        self.args = args
        self.ollama = ollama
        self._dir = None

    def tag(self):
        if self.args.llama_cpp_tag:
            return self.args.llama_cpp_tag
        version = self.ollama.version()
        if version:
            url = ('https://raw.githubusercontent.com/ollama/ollama/'
                   f'v{version[0]}.{version[1]}.{version[2]}/LLAMA_CPP_VERSION')
            try:
                tag = http_get(url).strip()
                if re.fullmatch(r'b\d+', tag):
                    log(f'Using llama.cpp {tag}, the build bundled with Ollama '
                        f'{version[0]}.{version[1]}.{version[2]}')
                    return tag
            except (urllib.error.URLError, ValueError) as exc:
                log(f'Could not look up the llama.cpp build for this Ollama ({exc}); '
                    'using the latest llama.cpp release')
        data = json.loads(http_get(f'{LLAMA_CPP_REPO.replace("github.com", "api.github.com/repos")}'
                                   '/releases/latest'))
        return data['tag_name']

    def dir(self):
        if self._dir is not None:
            return self._dir
        if self.args.llama_cpp:
            path = os.path.abspath(self.args.llama_cpp)
            if not os.path.exists(os.path.join(path, 'convert_hf_to_gguf.py')):
                fail(f'{path} does not look like a llama.cpp checkout')
        else:
            tag = self.tag()
            path = os.path.join(self.args.cache_dir, f'llama.cpp-{tag}')
            if not os.path.exists(os.path.join(path, 'convert_hf_to_gguf.py')):
                shutil.rmtree(path, ignore_errors=True)
                os.makedirs(self.args.cache_dir, exist_ok=True)
                self.runner.run(['git', 'clone', '--depth', '1', '--branch', tag,
                                 LLAMA_CPP_REPO, path])
        self._dir = path
        return path

    def find_binary(self, name):
        path = self.dir()
        for sub in ('prebuilt', 'build'):
            for root, _, files in os.walk(os.path.join(path, sub)):
                for cand in (name, name + '.exe'):
                    if cand in files:
                        return os.path.join(root, cand)
        return None

    def binary(self, name):
        """Path to a llama.cpp tool, downloading the prebuilt release for this
        platform the first time, or building from source when there is none
        (or with --build).
        """
        found = self.find_binary(name)
        if found:
            return found
        if self.runner.dry_run:
            return os.path.join(self.dir(), 'prebuilt', name)
        if not self.args.build and not self.args.llama_cpp:
            self.fetch_prebuilt()
            found = self.find_binary(name)
            if found:
                error = self.tool_error(found)
                if error is None:
                    return found
                fail(f'the prebuilt {name} does not run on this system:\n{error}\n'
                     'Install the missing shared library (on Debian/Ubuntu the usual ones '
                     'are libgomp1, libstdc++6, libssl3, zlib1g and libzstd1), or pass '
                     '--build to compile llama.cpp from source, which needs cmake and a '
                     'C++ compiler')
        self.build()
        found = self.find_binary(name)
        if found:
            return found
        fail(f'{name} was not produced by the llama.cpp build in {self.dir()}')

    def tool_error(self, path):
        """None when the tool runs, else the loader or program error text."""
        try:
            res = subprocess.run([path, '--help'], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return str(exc)
        out = res.stdout + res.stderr
        return None if 'usage' in out.lower() else out.strip()[-500:]

    def supported_architectures(self):
        """Sets of Hugging Face architecture names the converter can handle,
        as (text, mmproj).  The converter's listing is cached per checkout.
        """
        cache = os.path.join(self.dir(), 'supported-models.txt')
        if not os.path.exists(cache):
            res = self.runner.capture(self.convert_cmd() + ['--print-supported-models'])
            with open(cache, 'w', encoding='utf-8') as fptr:
                fptr.write(res.stdout + res.stderr)
        text, mmproj, current = set(), set(), None
        with open(cache, encoding='utf-8') as fptr:
            for line in fptr:
                if line.startswith('TEXT models'):
                    current = text
                elif line.startswith('MMPROJ models'):
                    current = mmproj
                elif line.strip().startswith('- ') and current is not None:
                    current.add(line.strip()[2:].strip())
        return text, mmproj

    def fetch_prebuilt(self):
        """Download the CPU release archive for this platform into prebuilt/."""
        tag = self.tag()
        system, machine = sys.platform, platform.machine().lower()
        arch = 'arm64' if machine in ('arm64', 'aarch64') else 'x64'
        if system.startswith('linux'):
            asset = f'llama-{tag}-bin-ubuntu-{arch}.tar.gz'
        elif system == 'darwin':
            asset = f'llama-{tag}-bin-macos-{arch}.tar.gz'
        elif system == 'win32':
            asset = f'llama-{tag}-bin-win-cpu-{arch}.zip'
        else:
            log(f'No prebuilt llama.cpp binaries for {system}/{machine}')
            return
        dest = os.path.join(self.dir(), 'prebuilt')
        url = f'{LLAMA_CPP_REPO}/releases/download/{tag}/{asset}'
        log(f'Downloading prebuilt llama.cpp tools: {url}')
        archive = os.path.join(self.dir(), asset)
        try:
            with urllib.request.urlopen(url, timeout=60) as resp, open(archive, 'wb') as fptr:
                shutil.copyfileobj(resp, fptr)
            shutil.rmtree(dest, ignore_errors=True)
            shutil.unpack_archive(archive, dest)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log(f'Could not fetch prebuilt binaries ({exc}); building from source')
            shutil.rmtree(dest, ignore_errors=True)
        finally:
            if os.path.exists(archive):
                os.remove(archive)

    def build(self):
        path = self.dir()
        build = os.path.join(path, 'build')
        missing = [tool for tool in ('cmake',) if not shutil.which(tool)]
        if not any(shutil.which(cxx) for cxx in ('c++', 'g++', 'clang++', 'cl')):
            missing.append('a C++ compiler (g++ or clang++)')
        if missing:
            fail('building llama.cpp needs ' + ' and '.join(missing) +
                 '; install them, or pass --llama-cpp with a checkout that is already built')
        log('Building llama.cpp tools (CPU only); this takes a few minutes the first time')
        self.runner.run([
            'cmake', '-S', path, '-B', build, '-DCMAKE_BUILD_TYPE=Release',
            '-DGGML_CUDA=OFF', '-DLLAMA_CURL=OFF', '-DLLAMA_BUILD_TESTS=OFF',
            '-DLLAMA_BUILD_EXAMPLES=OFF', '-DLLAMA_BUILD_SERVER=OFF'])
        self.runner.run([
            'cmake', '--build', build, '--config', 'Release', '-j', str(self.args.jobs),
            '--target', 'llama-quantize', 'llama-gguf-split'])

    def convert_cmd(self):
        """Command prefix running convert_hf_to_gguf.py in an environment with
        the converter's own pinned requirements (uv manages it).
        """
        path = self.dir()
        # uv ignores the CPU torch index named inside the requirements file, so
        # name it here; without it uv installs the multi-gigabyte CUDA torch.
        return ['uv', 'run', '--no-project', '--python', self.args.python,
                '--index', TORCH_CPU_INDEX, '--with-requirements', self.requirements(),
                os.path.join(path, 'convert_hf_to_gguf.py')]

    def requirements(self):
        """Path to a requirements file for the converter, generated from the
        checkout's own files with their -r includes inlined and the protobuf
        pin corrected: builds up to late 2026 cap protobuf below 5 while
        accepting sentencepiece 0.2.1+, whose generated code needs protobuf
        5.26 or later, and the old protobuf's C extension does not load on
        Python 3.15 either.
        """
        reqdir = os.path.join(self.dir(), 'requirements')
        out = os.path.join(reqdir, 'hf_to_ollama-convert.txt')
        if os.path.exists(out):
            return out
        lines = []

        def inline(name):
            with open(os.path.join(reqdir, name), encoding='utf-8') as fptr:
                for line in fptr:
                    line = line.strip()
                    if line.startswith('-r '):
                        inline(os.path.basename(line[3:].strip()))
                    elif line.startswith('--'):
                        continue
                    elif re.match(r'protobuf\b', line):
                        lines.append('protobuf>=5.26,<8.0.0')
                    elif line and not line.startswith('#'):
                        lines.append(line)

        inline('requirements-convert_hf_to_gguf.txt')
        with open(out, 'w', encoding='utf-8') as fptr:
            fptr.write('\n'.join(lines) + '\n')
        return out


def count_safetensors_tensors(model_dir):
    total = 0
    for root, _, files in os.walk(model_dir):
        for name in files:
            if not name.endswith('.safetensors'):
                continue
            try:
                with open(os.path.join(root, name), 'rb') as fptr:
                    (hlen,) = struct.unpack('<Q', fptr.read(8))
                    header = json.loads(fptr.read(hlen))
                total += sum(1 for k in header if k != '__metadata__')
            except (OSError, ValueError, struct.error):
                pass
    return total or None


def convert_progress(desc, total=None):
    """Progress callback for convert_hf_to_gguf.py: one bar while tensors are
    converted (desc, total tensors when known) and one while the file is
    written (percent).
    """
    def progress(line, bars):
        if ' --> ' in line:
            bars.get(desc, total).update(1)
            return
        m = re.search(r'Writing:\s+(\d+)%', line)
        if m:
            bars.advance_to('Writing GGUF', int(m.group(1)), total=100)
    return progress


def quantize_progress(desc):
    """Progress callback for llama-quantize, which prints [i/N] per tensor."""
    def progress(line, bars):
        m = re.match(r'^\[\s*(\d+)/\s*(\d+)\]', line)
        if m:
            bars.advance_to(desc, int(m.group(1)), total=int(m.group(2)))
    return progress


def model_has_vision(config):
    """Guess from the config.json contents whether the model has a vision
    encoder.
    """
    if any(key in config for key in VISION_CONFIG_KEYS):
        return True
    archs = config.get('architectures') or []
    return any(VISION_ARCH_RE.search(arch) for arch in archs)


def check_architecture(args, files, model_dir, llama):
    """Fetch only config.json and make sure llama.cpp can convert this
    architecture before anything large is downloaded.  Returns whether a
    vision projector should be exported.
    """
    from huggingface_hub import hf_hub_download
    names = [e.path for e in files]
    if 'config.json' not in names:
        fail(f'{args.repo_id} has no config.json, so it is not a transformers-format model '
             'and llama.cpp cannot convert it')
    hf_hub_download(args.repo_id, 'config.json', revision=args.revision, local_dir=model_dir)
    with open(os.path.join(model_dir, 'config.json'), encoding='utf-8') as fptr:
        config = json.load(fptr)
    # The converter picks the text architecture from text_config and the
    # projector architecture from vision_config when those exist, else from
    # the top level; accept any of those names.
    top = config.get('architectures') or [config.get('model_type') or 'unknown']
    text_names = (config.get('text_config') or {}).get('architectures') or []
    vision_names = (config.get('vision_config') or {}).get('architectures') or []
    text_archs, mmproj_archs = llama.supported_architectures()
    if not set(top + text_names) & text_archs:
        fail(f'{args.repo_id} is a {top[0]} model, which this llama.cpp cannot convert '
             '(see --print-supported-models in convert_hf_to_gguf.py for the list)')
    method = (config.get('quantization_config') or {}).get('quant_method')
    if method and method not in DEQUANT_METHODS and not args.force:
        fail(f'{args.repo_id} is stored as {method} quantized weights, which the converter '
             'cannot dequantize (it handles ' + ', '.join(sorted(DEQUANT_METHODS)) + '); '
             'look for an unquantized or GGUF version of the model, or pass --force to try')
    vision = args.vision or (not args.no_vision and model_has_vision(config))
    if vision and not set(top + vision_names) & mmproj_archs:
        fail(f'{args.repo_id} has a vision encoder but this llama.cpp cannot export a '
             f'projector for {top[0]}; rerun with --no-vision to import the text model only')
    log(f'Architecture {top[0]}: text conversion supported' +
        (', vision projector supported' if vision else ''))
    return vision


def quant_args(quant):
    """Map a quant name to (llama-quantize type, extra arguments)."""
    quant = quant.upper()
    m = re.fullmatch(r'(Q\d_K)_L', quant)
    if m:
        return m.group(1) + '_M', ['--output-tensor-type', 'q8_0', '--token-embedding-type', 'q8_0']
    m = re.fullmatch(r'(Q\d_K_[SM]|IQ\d_\w+|Q\d_\d)_L', quant)
    if m:
        return m.group(1), ['--output-tensor-type', 'q8_0', '--token-embedding-type', 'q8_0']
    return quant, []


def default_name(repo_id, quant):
    owner, name = repo_id.split('/', 1)
    is_gguf_repo = re.search(r'[-_.]gguf$', name, flags=re.I) is not None
    name = re.sub(r'[-_.]gguf$', '', name, flags=re.I)
    # bartowski-style GGUF repos encode the original owner as "owner_name".
    m = re.match(r'^([A-Za-z0-9.-]+)_(.+)$', name)
    if m and is_gguf_repo:
        owner, name = m.group(1), m.group(2)

    def clean(text, lower=True):
        text = re.sub(r'[^A-Za-z0-9._-]+', '-', text).strip('-._')
        return text.lower() if lower else text

    # Quant tags stay upper case, matching what pulling hf.co/...:Q4_K_M
    # produces.
    return f'{clean(owner)}/{clean(name)}:{clean(quant.upper(), lower=False)}'


def check_disk(path, needed, force):
    free = shutil.disk_usage(path).free
    log(f'Estimated space needed in {path}: {human(needed)}; free: {human(free)}')
    if free < needed:
        if force:
            log('warning: continuing despite insufficient free space (--force)')
        else:
            fail('not enough free disk space; use --work-dir on a larger volume or --force')


def list_repo(api, repo_id, revision):
    from huggingface_hub.utils import HfHubHTTPError
    try:
        entries = list(api.list_repo_tree(repo_id, revision=revision, recursive=True))
    except HfHubHTTPError as exc:
        fail(f'cannot list {repo_id}: {exc}\n'
             '(gated or private repos need a token: run "hf auth login" or set HF_TOKEN)')
    return [e for e in entries if hasattr(e, 'size')]


def select_gguf_files(files, quant):
    """Return (model_files, mmproj_file, available_quants) for a GGUF repo."""
    quants = {}
    for entry in files:
        base = os.path.basename(entry.path)
        if not base.lower().endswith('.gguf') or NOT_MODEL_RE.search(entry.path):
            continue
        m = QUANT_RE.search(base)
        if m:
            quants.setdefault(m.group(1).upper(), []).append(entry)
    chosen = quants.get(quant.upper(), [])
    if chosen:
        # Prefer files at the repo root when the same quant also appears in a
        # subfolder (some repos keep split copies in folders).
        dirs = {os.path.dirname(e.path) for e in chosen}
        if len(dirs) > 1:
            keep = '' if '' in dirs else min(dirs)
            chosen = [e for e in chosen if os.path.dirname(e.path) == keep]
        chosen.sort(key=lambda e: e.path)
    mmproj = None
    candidates = [e for e in files if os.path.basename(e.path).lower().startswith('mmproj') and
                  e.path.lower().endswith('.gguf')]
    for pref in ('f16', 'bf16', 'f32', ''):
        hits = [e for e in candidates
                if re.search(rf'(^|[-_.]){pref}([-_.]|$)', os.path.basename(e.path).lower())]
        if hits:
            mmproj = hits[0]
            break
    return chosen, mmproj, sorted(quants)


def download_files(repo_id, revision, entries, dest):
    from huggingface_hub import hf_hub_download
    paths = []
    for entry in entries:
        log(f'Downloading {entry.path} ({human(entry.size)})')
        paths.append(hf_hub_download(repo_id, entry.path, revision=revision, local_dir=dest))
    return paths


def import_gguf_repo(args, api, files, quant_override, work, runner, ollama, llama):
    quant = quant_override or args.quant
    chosen, mmproj, available = select_gguf_files(files, quant)
    if not chosen:
        fail(f'{args.repo_id} has no {quant} files; available quants: ' +
             (', '.join(available) or 'none'))
    total = sum(e.size for e in chosen) + (mmproj.size if mmproj else 0)
    split = len(chosen) > 1
    merge = split and (args.merge or not ollama.supports_split_gguf())
    check_disk(work, total * (2 if merge else 1), args.force)
    for entry in chosen:
        log(f'Selected {entry.path} ({human(entry.size)})')
    if mmproj:
        log(f'Selected vision projector {mmproj.path} ({human(mmproj.size)})')
    elif not args.no_vision:
        log('No vision projector (mmproj) in this repo')
    if args.dry_run:
        return None, None, quant
    if merge:
        # Get the tool before the large download so a missing prerequisite
        # fails early.
        llama.binary('llama-gguf-split')
    dest = os.path.join(work, 'download')
    paths = download_files(args.repo_id, args.revision, chosen, dest)
    mmproj_path = None
    if mmproj and not args.no_vision:
        mmproj_path = download_files(args.repo_id, args.revision, [mmproj], dest)[0]
    if merge:
        if not ollama.supports_split_gguf():
            log('This Ollama predates split GGUF import; merging the shards')
        merged = os.path.join(work, SPLIT_RE.sub(r'\1.gguf', os.path.basename(paths[0])))
        runner.run([llama.binary('llama-gguf-split'), '--merge', paths[0], merged])
        for path in paths:
            os.remove(path)
        model_ref = merged
    elif split:
        model_ref = SPLIT_RE.sub(r'\1-*.gguf', paths[0])
    else:
        model_ref = paths[0]
    return model_ref, mmproj_path, quant


def convert_repo(args, api, files, quant_override, work, runner, ollama, llama):
    from huggingface_hub import snapshot_download
    quant = quant_override or args.quant
    names = [e.path for e in files]
    has_safetensors = any(n.endswith('.safetensors') and not os.path.basename(n).startswith(
        'consolidated') for n in names)
    ignore = ['*.gguf', '*.onnx', '*.msgpack', '*.h5', '*.ckpt', 'onnx/*', 'coreml/*',
              'openvino/*', 'original/*', '*.md', '*.png', '*.jpg', '*.gif']
    if has_safetensors:
        ignore += ['*.bin', '*.pt', '*.pth', 'consolidated*']
    weights = sum(e.size for e in files if not any(
        glob_match(e.path, pat) for pat in ignore))
    # bf16 GGUF (about the download size), the quant (about a third) and slack.
    check_disk(work, int(weights * 2.6), args.force)
    log(f'Converting {args.repo_id}: {human(weights)} of source files')
    if args.dry_run:
        return None, None, quant
    for tool in ('git', 'uv'):
        if not shutil.which(tool):
            fail(f'{tool} is needed to fetch and run the llama.cpp converter')
    # Get the checkout and the quantize tool before the large download so a
    # missing prerequisite fails early.
    quantize = llama.binary('llama-quantize')
    model_dir = os.path.join(work, 'source')
    vision = check_architecture(args, files, model_dir, llama)
    base = args.repo_id.split('/', 1)[1]
    text_gguf = os.path.join(work, f'{base}-{args.outtype}.gguf')
    mmproj_path = os.path.join(work, f'mmproj-{base}-{args.mmproj_type}.gguf')
    qtype, extra = quant_args(quant)
    quant_gguf = os.path.join(work, f'{base}-{quant.upper()}.gguf')
    convert = llama.convert_cmd() + ['--model-name', base]
    # Each step leaves a marker so a rerun with the same --work-dir resumes.
    no_vision_marker = os.path.join(work, 'no-vision.done')
    if not (is_done(quant_gguf) and (is_done(mmproj_path) or os.path.exists(no_vision_marker))):
        if sources_present(files, ignore, model_dir):
            log(f'Reusing downloaded source files in {model_dir}')
        else:
            snapshot_download(args.repo_id, revision=args.revision, local_dir=model_dir,
                              ignore_patterns=ignore)
    if not is_done(quant_gguf):
        if is_done(text_gguf):
            log(f'Reusing converted {text_gguf}')
        else:
            convert_text(runner, convert + ['--outtype', args.outtype, '--outfile', text_gguf,
                                            model_dir],
                         args.converter_arg or [], count_safetensors_tensors(model_dir))
            mark_done(text_gguf)
    vision = convert_projector(args, runner, convert, model_dir, mmproj_path, no_vision_marker,
                               vision)
    if is_done(quant_gguf):
        log(f'Reusing quantized {quant_gguf}')
    else:
        runner.run([quantize] + extra + [text_gguf, quant_gguf, qtype, str(args.jobs)],
                   progress=quantize_progress(f'Quantizing to {quant.upper()}'))
        mark_done(quant_gguf)
        os.remove(text_gguf)
    if not args.keep:
        shutil.rmtree(model_dir, ignore_errors=True)
    return quant_gguf, mmproj_path if vision else None, quant


def convert_projector(args, runner, convert, model_dir, mmproj_path, no_vision_marker, vision):
    """Export the vision projector when check_architecture() decided the model
    has one.  Returns whether a projector is available.
    """
    if is_done(mmproj_path):
        log(f'Reusing converted projector {mmproj_path}')
        return True
    if not vision:
        with open(no_vision_marker, 'w', encoding='utf-8') as fptr:
            fptr.write('ok\n')
        return False
    try:
        runner.run(convert + ['--mmproj', '--outtype', args.mmproj_type,
                              '--outfile', mmproj_path, model_dir] + (args.mmproj_arg or []),
                   progress=convert_progress('Converting projector'))
    except subprocess.CalledProcessError:
        fail('the model looks like it has a vision encoder but llama.cpp could not '
             'export a projector for it; rerun with --no-vision to import text only')
    mark_done(mmproj_path)
    return True


def sources_present(files, ignore, model_dir):
    """True when every repo file the download would fetch already exists in
    model_dir with the listed size, so the download (and its progress bars)
    can be skipped on a resume.
    """
    for entry in files:
        if any(glob_match(entry.path, pat) for pat in ignore):
            continue
        path = os.path.join(model_dir, entry.path)
        if not os.path.isfile(path) or os.path.getsize(path) != entry.size:
            return False
    return True


def is_done(path):
    return os.path.exists(path) and os.path.exists(path + '.done')


def mark_done(path):
    with open(path + '.done', 'w', encoding='utf-8') as fptr:
        fptr.write('ok\n')


def convert_text(runner, cmd, extra, total):
    """Run the text-model conversion, retrying with --no-nextn when the
    converter expects multi-token-prediction layers the checkpoint lacks (for
    instance post-trained Qwen3.5 models that dropped the MTP head).
    """
    progress = convert_progress('Converting', total)
    try:
        runner.run(cmd + extra, progress=progress, show_tail=False)
    except subprocess.CalledProcessError as exc:
        if 'opt_num_mtp_layers' in (exc.output or '') and '--no-nextn' not in extra:
            log('The converter expected multi-token-prediction layers that this checkpoint '
                'lacks; retrying with --no-nextn')
            runner.run(cmd + extra + ['--no-nextn'], progress=progress)
            return
        if not runner.verbose:
            log('--- last output lines ---')
            log(exc.output or '')
        raise


def glob_match(path, pattern):
    return fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(os.path.basename(path), pattern)


def write_modelfile(work, model_ref, mmproj_path, args):
    lines = [f'FROM {model_ref}']
    if mmproj_path:
        lines.append(f'FROM {mmproj_path}')
    for key, value in args.parameter or []:
        lines.append(f'PARAMETER {key} {value}')
    if args.system:
        lines.append(f'SYSTEM """{args.system}"""')
    path = os.path.join(work, 'Modelfile')
    with open(path, 'w', encoding='utf-8') as fptr:
        fptr.write('\n'.join(lines) + '\n')
    log('Modelfile:\n  ' + '\n  '.join(lines))
    return path


def main():
    parser = argparse.ArgumentParser(
        description=__doc__.split('\n\n')[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split('Examples::', 1)[1] if 'Examples::' in __doc__ else None)
    parser.add_argument('model', help='Hugging Face model: URL, hf.co/owner/name[:quant], '
                        'or owner/name')
    parser.add_argument('--quant', '-q', default='Q4_K_M',
                        help='Quant to download or produce (default: %(default)s).  '
                        'A trailing _L keeps embeddings and output at Q8_0.')
    parser.add_argument('--name', '-n', help='Ollama model name (default: owner/name:quant '
                        'derived from the repo)')
    parser.add_argument('--revision', help='Repo revision (branch, tag or commit)')
    parser.add_argument('--work-dir', help='Directory for downloads and intermediate files '
                        '(default: a new temporary directory under --tmp-dir)')
    parser.add_argument('--tmp-dir', default=tempfile.gettempdir(),
                        help='Where to create the work directory (default: %(default)s)')
    parser.add_argument('--keep', action='store_true',
                        help='Keep the work directory after a successful import')
    parser.add_argument('--no-create', action='store_true',
                        help='Stop after writing the Modelfile; do not run ollama create '
                        '(implies --keep)')
    parser.add_argument('--no-vision', action='store_true',
                        help='Do not include a vision projector even if one is available')
    parser.add_argument('--vision', action='store_true',
                        help='Try to export a vision projector even if none is detected')
    parser.add_argument('--converter-arg', action='append', metavar='ARG',
                        help='Extra argument for convert_hf_to_gguf.py when converting the '
                        'text model (repeatable; use --converter-arg=--flag for flags)')
    parser.add_argument('--mmproj-arg', action='append', metavar='ARG',
                        help='Extra argument for convert_hf_to_gguf.py when converting the '
                        'vision projector (repeatable)')
    parser.add_argument('--mmproj-type', default='f16', choices=['f16', 'bf16', 'f32'],
                        help='Precision for a converted vision projector (default: %(default)s)')
    parser.add_argument('--outtype', default='auto',
                        choices=['auto', 'bf16', 'f16', 'f32'],
                        help='Unquantized GGUF type produced by the converter '
                        '(default: %(default)s, which follows the source dtype)')
    parser.add_argument('--merge', action='store_true',
                        help='Merge split GGUF files even when Ollama could import them')
    parser.add_argument('--parameter', '-p', nargs=2, action='append', metavar=('KEY', 'VALUE'),
                        help='Add a PARAMETER line to the Modelfile (repeatable)')
    parser.add_argument('--system', help='Add a SYSTEM prompt to the Modelfile')
    parser.add_argument('--ollama', default='ollama', help='Ollama binary (default: %(default)s)')
    parser.add_argument('--llama-cpp', help='Existing llama.cpp checkout to use instead of '
                        'cloning one')
    parser.add_argument('--llama-cpp-tag', help='llama.cpp tag to clone (default: the build '
                        'bundled with the installed Ollama, else the latest release)')
    parser.add_argument('--build', action='store_true',
                        help='Build the llama.cpp tools from source (needs cmake and a C++ '
                        'compiler) instead of downloading the prebuilt release binaries')
    parser.add_argument('--cache-dir', default=os.path.join(
        os.environ.get('XDG_CACHE_HOME', os.path.expanduser('~/.cache')), 'hf_to_ollama'),
        help='Where llama.cpp checkouts are kept (default: %(default)s)')
    parser.add_argument('--python', default=f'{sys.version_info.major}.{sys.version_info.minor}',
                        help='Python version uv uses for the converter environment '
                        '(default: the one running this script, %(default)s)')
    parser.add_argument('--jobs', '-j', type=int, default=os.cpu_count() or 4,
                        help='Threads for building and quantizing (default: %(default)s)')
    parser.add_argument('--force', action='store_true',
                        help='Continue even if free disk space looks insufficient')
    parser.add_argument('--dry-run', action='store_true',
                        help='Show what would be downloaded and run, without doing it')
    parser.add_argument('--verbose', '-v', action='store_true',
                        help='Show all subprocess output instead of progress bars')
    args = parser.parse_args()

    from huggingface_hub import HfApi

    args.repo_id, quant_override, revision = parse_model_ref(args.model)
    args.revision = args.revision or revision
    runner = Runner(verbose=args.verbose, dry_run=args.dry_run)
    ollama = Ollama(runner, args.ollama)
    llama = LlamaCpp(runner, args, ollama)
    if not ollama.version() and not args.no_create and not args.dry_run:
        fail(f'cannot run {args.ollama!r}; install Ollama, use --ollama, or pass --no-create')
    api = HfApi()
    files = list_repo(api, args.repo_id, args.revision)
    names = [e.path for e in files]
    is_gguf = any(n.lower().endswith('.gguf') and not NOT_MODEL_RE.search(n) for n in names)
    has_weights = any(n.endswith(('.safetensors', '.bin', '.pth', '.pt')) for n in names)
    if not is_gguf and not has_weights:
        fail(f'{args.repo_id} has neither GGUF nor safetensors/pytorch weights')
    if args.work_dir:
        work = os.path.abspath(args.work_dir)
        os.makedirs(work, exist_ok=True)
    elif args.dry_run:
        work = os.path.abspath(args.tmp_dir)
    else:
        work = tempfile.mkdtemp(prefix='hf_to_ollama-', dir=args.tmp_dir)
    log(f'Work directory: {work}')
    handler = import_gguf_repo if is_gguf else convert_repo
    try:
        model_ref, mmproj_path, quant = handler(
            args, api, files, quant_override, work, runner, ollama, llama)
    except (Exception, SystemExit, KeyboardInterrupt):
        if not args.dry_run:
            log(f'Files are kept in {work}; rerun with --work-dir {work} to resume')
        raise
    name = args.name or default_name(args.repo_id, quant)
    if args.dry_run:
        log(f'Would create Ollama model {name}')
        return
    modelfile = write_modelfile(work, model_ref, mmproj_path, args)
    if args.no_create:
        log(f'Modelfile written to {modelfile}; files kept in {work}')
        log(f'To import: (cd {work} && ollama create {name} -f Modelfile)')
        return
    ollama.create(name, modelfile, work)
    info = ollama.show(name)
    log(info.strip())
    if mmproj_path and 'vision' not in info.lower():
        log('warning: Ollama does not report a vision capability for the created model')
    if args.keep or args.work_dir:
        log(f'Files kept in {work}')
    else:
        shutil.rmtree(work, ignore_errors=True)
    log(f'Created Ollama model {name}')


if __name__ == '__main__':
    main()
