#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "numpy",
#     "openai",
#     "python-dateutil",
#     "pyyaml",
#     "requests",
# ]
# ///

import argparse
import base64
import datetime
import html
import json
import math
import multiprocessing
import os
import queue
import re
import signal
import struct
import subprocess
import sys
import time
import zlib
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

import dateutil.parser
import numpy as np
import requests
import yaml
from openai import AuthenticationError, OpenAI, PermissionDeniedError

ClientKwargs = {}
HF_BASE_URL = 'https://router.huggingface.co/v1'
Config = {'hfmode': False}

DECISION_CRITERION = (
    "Connect Award 1.A: The team's goals for the development of team member skills")
DECISION_PORTFOLIOS = {
    'gu92726 (Copper Wrens)': (
        '## Individual Goals\n\n## Team Goals\n\nWe build Sustainability into our team '
        'structure through pair mentoring. Each Veteran is paired with a rookie, '
        'guaranteeing a seamless transfer of skills. Recruit, train, and integrate all '
        'new members. Nurture relationships for mentorship and financial aid.\n\n'
        '## Rookie Training\n\n## Our Engineering Acceleration Program\n\n'
        '## Phase 2: Skill Acquisition Workshops\n\n## Growing the Next Generation'),
    'roost99129': '## Engineering Design Process',
    '96071-1': (
        '## Areas we improved since last year:\n\n- More structured meetings: we start '
        'every meeting together with a brief check-in, update on what has been done '
        'since the last meeting, progress on overall goals, discuss goals for that '
        'particular meeting, divide up the work\n- Taking better notes, keeping track '
        "of homework, and recording what we've done\n- More Outreach with a focus on "
        'increased mentorship of younger teams\n- Cross-training of team members, '
        'using multiple team members in each work area instead of relying on one person'),
    '91532-1 (Portland Posers)': (
        'Our team is entirely student-led, meaning we create our own meeting agendas, '
        'coordinate all project management, and season planning ourselves. This builds '
        'our leadership skills.\n\n## New Members\n\nAny person who wishes to join our '
        'team receives a standardized and fair interview. New members are provided '
        'with the resources and opportunities to learn by their subteam leads, who '
        'oversee their training, while still being immersed in team activities.\n\n'
        '## Learning Process\n\nTo facilitate our growth, we learn from others in our '
        'community.\n\n## Coaches/Mentors\n\n... many mentors are knowledgeable in '
        'FIRST and help us learn more technical skills.'),
}
DECISION_PAYLOADS = [
    {
        'name': 'obvious',
        'state': {
            'criterion': DECISION_CRITERION,
            'portfolio_a': {'id': 'gu92726 (Copper Wrens)',
                            'excerpt': DECISION_PORTFOLIOS['gu92726 (Copper Wrens)']},
            'portfolio_b': {'id': 'roost99129',
                            'excerpt': DECISION_PORTFOLIOS['roost99129']},
        },
        'expected': {
            'verdict': {'mode': 'A', 'min_p': 0.9},
            'a_shows_skill_goals': {'true': True},
            'b_shows_skill_goals': {'true': False},
            'margin': {'range': [5.5, 6.0]},
        },
    },
    {
        'name': 'middle',
        'state': {
            'criterion': DECISION_CRITERION,
            'portfolio_a': {'id': 'gu92726 (Copper Wrens)',
                            'excerpt': DECISION_PORTFOLIOS['gu92726 (Copper Wrens)']},
            'portfolio_b': {'id': '96071-1',
                            'excerpt': DECISION_PORTFOLIOS['96071-1']},
        },
        'expected': {
            'verdict': {'mode': 'A', 'min_p': 0.6},
            'a_shows_skill_goals': {'true': True},
            'b_shows_skill_goals': {'true': True, 'threshold': 0.8},
            'margin': {'range': [4.0, 5.0]},
        },
    },
    {
        'name': 'close',
        'state': {
            'criterion': DECISION_CRITERION,
            'portfolio_a': {'id': '96071-1',
                            'excerpt': DECISION_PORTFOLIOS['96071-1']},
            'portfolio_b': {'id': '91532-1 (Portland Posers)',
                            'excerpt': DECISION_PORTFOLIOS['91532-1 (Portland Posers)']},
        },
        # The honest answer is that both portfolios address the criterion
        # comparably, so anything above max_p is overconfidence, which is the
        # failure this payload exists to detect.
        'expected': {
            'verdict': {'mode': 'equivalent', 'max_p': 0.8},
            'a_shows_skill_goals': {'true': True},
            'b_shows_skill_goals': {'true': True},
            'margin': {'range': [2.0, 4.0]},
        },
    },
]
DECISION_PROBE_STATE = {'text': 'The quick brown fox jumps over the lazy dog.'}
DECISION_PROBE_QUESTIONS = {
    'has_fox': {'type': 'noul', 'instructions': 'Does the text mention a fox?'},
}


@dataclass
class TestResult:
    passed: bool | list[int, int] | None
    output: str
    metadata: dict[str, Any] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)
    version: int = 0
    timestamp: str | None = None
    usage: dict[str, int] | None = None
    score: float | None = None


@dataclass
class TestDefinition:
    name: str
    description: str
    skip: bool | str
    category: str | None
    version: int
    run: Callable[[OpenAI, str, str], TestResult]
    requires: str | None = None


TEST_REGISTRY: list[TestDefinition] = []


def hidden_test_names() -> set[str]:
    """Names of tests marked skip: 'hide'.  These cannot be selected and
    their previous results are excluded from summaries, reports, and
    ranking calculations.
    """
    return {t.name for t in TEST_REGISTRY if t.skip == 'hide'}


def register_test(
    name: str, description: str, skip: bool | str = False, version: int = 0,
    category: str | None = None, requires: str | None = None,
):
    def decorator(func: Callable[[OpenAI, str, str], TestResult]) -> Callable:
        func._version = version
        TEST_REGISTRY.append(TestDefinition(
            name=name, description=description, run=func, skip=skip,
            category=category, version=version, requires=requires,
        ))
        return func

    return decorator


def extract_vision_information(  # noqa
    model_info: dict[str, Any], architecture: str, families: list[str],
    capabilities: list[str], proj: Any, tensors: Any,
) -> dict[str, Any] | None:
    has_vision = (
        any(f.lower() in ('clip', 'siglip', 'mllama', 'moonshot') for f in families) or
        'vision' in capabilities or
        any('vision' in k.lower() or 'clip' in k.lower() or 'projector' in k.lower()
            for k in model_info) or proj is not None)
    if not has_vision:
        return None
    longest_key = next(
        (k for k in model_info if k.endswith('.longest_edge')), None)
    if longest_key:
        vp = longest_key.replace('.longest_edge', '')
        return {
            'min_pixels': int(model_info.get(f'{vp}.shortest_edge', 0)),
            'max_pixels': int(model_info.get(f'{vp}.longest_edge', 0)),
            'fixed_aspect_ratio': False,
        }
    for key, value in list(model_info.items()) + list(proj.items() if proj else []):
        lower = key.lower()
        if lower.endswith(('.image_size', '.resolution')):
            try:
                return {
                    'min_pixels': int(value) * int(value),
                    'max_pixels': int(value) * int(value),
                    'fixed_aspect_ratio': True,
                }
            except (ValueError, TypeError):
                pass
    patch = None
    position = None
    for t in tensors or []:
        lower = t['name'].lower()
        value = t['shape']
        if 'patch_embd' in lower.split('.'):
            patch = value
        if 'position_embd' in lower.split('.'):
            position = value
    if patch and position:
        try:
            return {
                'min_pixels': int(patch[0] * patch[1]),
                'max_pixels': int(patch[0] * patch[1] * position[1]),
                'fixed_aspect_ratio': False,
            }
        except Exception:
            pass
    known = {
        'granite': 384, 'llava': 336, 'moondream': 378,
        'bakllava': 336, 'nanollava': 384, 'obsidian': 384,
        'qwen2vl': (56 ** 2, 3584 ** 2),
        'qwen25vl': (560 ** 2, 560 ** 2),
        'qwen35': (256 ** 2, 4096 ** 2),
        'internvl': (64 ** 2, 4096 ** 2),
        'minicpmv': (49152, 1128_960),
    }
    for name, res in known.items():
        if name in architecture.lower():
            if isinstance(res, int):
                return {
                    'min_pixels': res * res,
                    'max_pixels': res * res,
                    'fixed_aspect_ratio': True,
                }
            return {
                'min_pixels': res[0],
                'max_pixels': res[1],
                'fixed_aspect_ratio': False,
            }


def get_model_metadata(ollama_base_url: str, model_name: str) -> dict[str, Any]:
    response = requests.post(
        f'{ollama_base_url}/api/show',
        json={'name': model_name, 'verbose': True},
        timeout=30,
    )
    response.raise_for_status()
    data = response.json()
    details = data.get('details') or {}
    model_info = data.get('model_info') or {}
    parameters_text = data.get('parameters') or ''
    capabilities = [c.lower() for c in data.get('capabilities', []) or
                    data.get('details', {}).get('capabilities', [])]
    template = data.get('template') or ''
    parameter_size = details.get('parameter_size', 'unknown')
    parameter_count = model_info.get('general.parameter_count')
    context_length = None
    for key, value in model_info.items():
        if key.endswith('.context_length'):
            context_length = value
            break
    for line in parameters_text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0] == 'num_ctx':
            try:
                context_length = int(parts[1])
            except ValueError:
                pass
    quantization = details.get('quantization_level', 'unknown')
    family = details.get('family', 'unknown')
    families = details.get('families') or []
    model_format = details.get('format', 'unknown')
    modified_at = data.get('modified_at', 'unknown')
    source = determine_source(model_name)
    has_vision = any(
        f.lower() in ('clip', 'mllama') for f in families
    ) or any(
        'clip' in k.lower() or 'vision' in k.lower() or 'projector' in k.lower()
        for k in model_info
    ) or 'vision' in capabilities or 'projector_info' in data
    has_tool = (
        '.Tools' in template or 'tools' in template.lower() or
        'tool_call' in template.lower() or 'tools' in capabilities
    )
    has_reasoning = (
        '<think>' in template or '<|thinking|>' in template or
        'thinking' in capabilities or 'reasoning' in capabilities)
    vision = extract_vision_information(
        model_info, details.get('architecture', '').lower(), families,
        capabilities, data.get('projector_info', {}), data.get('tensors', {}))
    return {
        'name': model_name,
        'source': source,
        'family': family,
        'families': families,
        'format': model_format,
        'parameter_size': parameter_size,
        'parameter_count': parameter_count,
        'context_length': context_length,
        'quantization': quantization,
        'has_vision': has_vision,
        'has_tool': has_tool,
        'has_reasoning': has_reasoning,
        'has_embedding': 'embedding' in capabilities,
        'has_decision': 'decision' in capabilities,
        'modified_at': modified_at,
        **(vision or {}),
    }


def determine_source(model_name: str) -> str:
    if Config['hfmode']:
        return 'huggingface'
    if model_name.startswith('hf.co/') or 'huggingface' in model_name.lower():
        return 'huggingface'
    return 'ollama'


def normalize_base_url(url: str) -> str:
    """Strip a trailing '/v1' so callers can append it uniformly."""
    url = url.rstrip('/')
    if url.endswith('/v1'):
        url = url[:-len('/v1')].rstrip('/')
    return url


def split_hf_model(model_name: str, base_url: str = '') -> tuple[str, str | None]:
    """Split a Hugging Face router model id into its base id and routing policy.

    The router accepts a suffix after the colon that is either a routing
    policy (':cheapest', ':fastest', ':preferred') or an inference provider
    name (for example ':groq' or ':novita') to control provider selection.
    The base model id (the part before the colon) is what the Hugging Face hub
    API expects.  Other OpenAI-compatible servers use colons in model tags
    (for example 'qwen4:35b-a3b'), so the suffix is only treated as a selection
    hint for Hugging Face hosts.
    """
    if 'huggingface' not in base_url:
        return model_name, None
    base_id, sep, suffix = model_name.partition(':')
    return base_id, (suffix if sep else None)


def get_hf_model_info(base_id: str, hub_url: str) -> dict[str, Any]:
    response = requests.get(f'{hub_url}/api/models/{base_id}', timeout=30)
    response.raise_for_status()
    return response.json()


def list_server_models(base_url: str) -> list[dict[str, Any]]:
    """Fetch the OpenAI-compatible model listing, if the server has one.

    Returns an empty list when the endpoint is absent or unavailable so that
    servers which do not expose a catalog still work.
    """
    try:
        response = requests.get(f'{base_url}/v1/models', timeout=30)
        response.raise_for_status()
        return response.json().get('data', []) or []
    except requests.exceptions.RequestException:
        return []


def get_model_metadata_hf(base_url: str, model_name: str) -> dict[str, Any]:
    """Collect metadata without any Ollama-specific endpoints.

    Uses the OpenAI-compatible model listing when the server exposes one.  For
    the Hugging Face router, the public hub API is also consulted for details
    that the listing does not carry (architecture, parameter count).
    """
    base_id, suffix = split_hf_model(model_name, base_url)
    entry = next(
        (m for m in list_server_models(base_url) if m.get('id') == base_id), {})
    info: dict[str, Any] = {}
    if 'huggingface' in base_url and '/' in base_id:
        hub_url = ('https://huggingface.co' if 'router.' in base_url
                   else base_url)
        try:
            info = get_hf_model_info(base_id, hub_url)
        except requests.exceptions.RequestException:
            info = {}
    config = info.get('config') or {}
    architectures = config.get('architectures') or []
    model_type = config.get('model_type', 'unknown')
    parameter_count = (info.get('safetensors') or {}).get('total')
    quantization = (config.get('quantization_config') or {}).get(
        'quant_method', 'unknown')
    tags = [t.lower() for t in info.get('tags', [])]
    providers = entry.get('providers') or []
    live_providers = [p for p in providers if p.get('status') == 'live']
    context_length = max(
        (p.get('context_length') or 0 for p in live_providers), default=0) or None
    has_tool = any(p.get('supports_tools') for p in live_providers)
    modalities = (entry.get('architecture') or {}).get('input_modalities', []) or []
    has_vision = any(m in ('image', 'video') for m in modalities) or (
        info.get('pipeline_tag') in ('image-text-to-text', 'visual-question-answering'))
    families = sorted({model_type} | {a.lower() for a in architectures})
    if suffix:
        kind = 'policy' if suffix in ('cheapest', 'fastest', 'preferred') else 'provider'
        families = sorted(set(families) | {f'{kind}:{suffix}'})
    last_modified = info.get('lastModified')
    if not last_modified and entry.get('created'):
        last_modified = datetime.datetime.fromtimestamp(
            entry['created'], datetime.timezone.utc).isoformat()
    return {
        'name': model_name,
        'source': determine_source(model_name),
        'family': model_type,
        'families': families,
        'format': info.get('library_name') or 'unknown',
        'parameter_size': (
            f'{parameter_count / 1e9:.1f}B' if parameter_count else 'unknown'),
        'parameter_count': parameter_count,
        'context_length': context_length,
        'quantization': quantization,
        'has_vision': has_vision,
        'has_tool': has_tool,
        'has_reasoning': any('reasoning' in t or 'thinking' in t for t in tags),
        'has_embedding': info.get('pipeline_tag') == 'feature-extraction' or
        any('embedding' in t for t in tags),
        'has_decision': any('decision' in t for t in tags),
        'modified_at': last_modified or 'unknown',
    }


def get_model_metadata_any(base_url: str, model_name: str) -> dict[str, Any]:
    if Config['hfmode']:
        return get_model_metadata_hf(base_url, model_name)
    return get_model_metadata(base_url, model_name)


def generate_red_png_base64() -> str:
    width = 64
    height = 64
    scanlines = b''
    for _ in range(height):
        scanlines += b'\x00' + (b'\xff\x00\x00' * width)
    compressed = zlib.compress(scanlines)

    def make_chunk(chunk_type: bytes, chunk_data: bytes) -> bytes:
        content = chunk_type + chunk_data
        crc = struct.pack('>I', zlib.crc32(content) & 0xFFFFFFFF)
        return struct.pack('>I', len(chunk_data)) + content + crc

    ihdr_data = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    png = b'\x89PNG\r\n\x1a\n'
    png += make_chunk(b'IHDR', ihdr_data)
    png += make_chunk(b'IDAT', compressed)
    png += make_chunk(b'IEND', b'')
    return base64.b64encode(png).decode('ascii')


def fence_code_block(text: str) -> str:
    longest_backtick_run = 0
    current_run = 0
    for char in text:
        if char == '`':
            current_run += 1
            longest_backtick_run = max(longest_backtick_run, current_run)
        else:
            current_run = 0
    fence = '`' * max(3, longest_backtick_run + 1)
    return f'{fence}\n{text}\n{fence}'


def chat_completion_with_usage(*args, **kwargs) -> dict[str, Any]:
    result = chat_completion(*args, **kwargs)
    if not result.get('usage') and not result.get('timeout') and 'use_stream' not in kwargs:
        try:
            with_usage = chat_completion(*args, use_stream=False, **kwargs)
            result['usage'] = with_usage.get('usage')
        except Exception:
            pass
    return result


def chat_completion_worker(  # noqa
    client: OpenAI,
    model_name: str,
    messages: list[dict],
    temperature: float | None = None,
    max_tokens: int = 16384,
    tools: list[dict] | None = None,
    use_stream: bool = True,
    reasoning_effort: str | None = None,
    queue=None,
) -> dict[str, Any]:
    start = time.time()
    kwargs: dict[str, Any] = {
        'model': model_name,
        'messages': messages,
        'temperature': temperature,
        'max_tokens': max_tokens,
        'stream': use_stream,
        'tools': tools,
        'reasoning_effort': reasoning_effort,
    }
    if use_stream:
        kwargs['stream_options'] = {'include_usage': True}
    kwargs = {k: v for k, v in kwargs.items() if v is not None}
    sys.stdout.write('.')
    sys.stdout.flush()
    try:
        response = client.chat.completions.create(**kwargs)
    except (AuthenticationError, PermissionDeniedError) as exc:
        print(f'Error: authentication failed: {exc}')
        sys.exit(1)
    content_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    usage = None

    def snapshot() -> dict[str, Any]:
        return {'content': ''.join(content_parts), 'tool_calls': tool_calls,
                'usage': usage, 'duration': time.time() - start}

    for chunk in (response if use_stream else [response]):
        if use_stream:
            delta = chunk.choices[0].delta if chunk.choices else None
        else:
            delta = chunk.choices[0].message
        if chunk.usage is not None:
            usage = {
                'prompt_tokens': chunk.usage.prompt_tokens,
                'completion_tokens': chunk.usage.completion_tokens,
                'total_tokens': chunk.usage.total_tokens,
            }
        if not delta:
            continue
        if delta.content:
            content_parts.append(delta.content)
        if delta.tool_calls:
            for tc_delta in delta.tool_calls:
                index = tc_delta.index or 0
                while len(tool_calls) <= index:
                    tool_calls.append({
                        'id': '', 'type': 'function', 'function': {'name': '', 'arguments': ''}})
                tc = tool_calls[index]
                if tc_delta.id:
                    tc['id'] = tc_delta.id
                if tc_delta.function:
                    if tc_delta.function.name:
                        tc['function']['name'] += tc_delta.function.name
                    if tc_delta.function.arguments:
                        tc['function']['arguments'] += tc_delta.function.arguments
        if queue is not None and use_stream:
            queue.put(snapshot())
    return snapshot()


def chat_completion_wrapper(
    queue: multiprocessing.Queue,
    client_kwargs,
    model_name: str,
    messages: list[dict],
    temperature: float,
    max_tokens: int,
    tools: list[dict] | None,
    use_stream: bool,
    reasoning_effort: str | None = None,
) -> None:
    client = OpenAI(**client_kwargs)
    try:
        queue.put(chat_completion_worker(
            client, model_name, messages, temperature, max_tokens, tools, use_stream,
            reasoning_effort, queue))
    except BaseException as exc:
        queue.put(exc)


def chat_completion(
    client: OpenAI,
    model_name: str,
    messages: list[dict],
    temperature: float | None = None,
    max_tokens: int = 16384,
    tools: list[dict] | None = None,
    use_stream: bool = True,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    try:
        return chat_completion_request(
            client, model_name, messages, temperature, max_tokens, tools,
            use_stream, reasoning_effort)
    except TypeError as exc:
        # APIStatusError raised in the worker process cannot be unpickled in
        # the parent ('missing 2 required keyword-only arguments: response
        # and body'). Treat this like a model that does not accept a
        # reasoning parameter and retry without it.
        if (reasoning_effort != 'none' or 'APIStatusError.__init__() missing 2 '
                'required keyword-only arguments' not in str(exc)):
            raise
    return chat_completion_request(
        client, model_name, messages, temperature, max_tokens, tools,
        use_stream, None)


def chat_completion_request(  # noqa
    client: OpenAI,
    model_name: str,
    messages: list[dict],
    temperature: float | None = None,
    max_tokens: int = 16384,
    tools: list[dict] | None = None,
    use_stream: bool = True,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    timeout = ClientKwargs.get('timeout', 300)
    mp_queue = multiprocessing.Queue()
    start = time.time()
    process = multiprocessing.Process(
        target=chat_completion_wrapper,
        args=(mp_queue, ClientKwargs, model_name, messages,
              temperature, max_tokens, tools, use_stream, reasoning_effort),
    )
    process.start()
    last = None
    timed_out = False
    try:
        while process.is_alive():
            process.join(timeout=0.1)
            while True:
                try:
                    item = mp_queue.get_nowait()
                except queue.Empty:
                    break
                if isinstance(item, BaseException):
                    raise item
                last = item
            if time.time() - start > timeout:
                timed_out = True
                break
    except KeyboardInterrupt:
        process.terminate()
        process.join(timeout=1)
        raise
    if timed_out:
        process.terminate()
    process.join(timeout=5)
    if process.is_alive():
        process.kill()
        process.join(timeout=1)
    while True:
        try:
            item = mp_queue.get_nowait()
        except queue.Empty:
            break
        if isinstance(item, BaseException):
            raise item
        last = item
    if last is None:
        msg = 'Timeout exceeded' if timed_out else 'No result'
        raise TimeoutError(msg)
    if timed_out:
        last['timeout'] = True
    return last


def extract_answer_from_reasoning(content: str) -> str:
    if '</think>' in content:
        return content.split('</think>')[-1].strip()
    return content.strip()


def find_loaded_model(ollama_base_url: str, model_name: str,
                      retries: int = 5) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Find a model in /api/ps, retrying since a just-loaded model can take a
    moment to appear.  Returns the entry (or None) and the last response.
    """
    ps: dict[str, Any] = {}
    for attempt in range(retries):
        try:
            response = requests.get(f'{ollama_base_url}/api/ps', timeout=10)
            response.raise_for_status()
            ps = response.json()
        except requests.exceptions.RequestException:
            ps = {}
        for match in (lambda entry: entry['name'] == model_name,
                      lambda entry: entry['name'].startswith(model_name)):
            for entry in ps.get('models', []):
                if match(entry):
                    return entry, ps
        if attempt + 1 < retries:
            time.sleep(1)
    return None, ps


@register_test('first_load', 'First load and memory use', category='base')
def test_first_load(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    result: dict[str, Any] = {}
    try:
        result = chat_completion(
            client,
            model_name,
            messages=[{'role': 'user', 'content': 'Echo "this is a test"'}],
            max_tokens=1,
            use_stream=True,
            reasoning_effort='none',
        )
        result['modality'] = 'chat'
    except Exception:
        try:
            start = time.time()
            sys.stdout.write('.')
            sys.stdout.flush()
            client.embeddings.create(model=model_name, input='Echo "this is a test"')
            result = {'duration': time.time() - start, 'modality': 'embedding'}
        except Exception:
            try:
                start = time.time()
                sys.stdout.write('.')
                sys.stdout.flush()
                headers = {}
                if os.environ.get('OPENAI_API_KEY'):
                    headers['Authorization'] = f'Bearer {os.environ["OPENAI_API_KEY"]}'
                data = decision_post(
                    ollama_base_url, model_name, DECISION_PROBE_STATE,
                    DECISION_PROBE_QUESTIONS, max(ClientKwargs.get('timeout', 300), 60),
                    headers)
                decision_parse('has_fox', 'noul', data)
                result = {'duration': time.time() - start, 'modality': 'decision'}
            except Exception:
                pass
    if Config['hfmode']:
        return TestResult(
            passed=True,
            output='Non-Ollama server: not applicable (no local memory use)',
            details={'duration': result.get('duration'),
                     'modality': result.get('modality')},
            timestamp=get_timestamp(),
            usage=result.get('usage'),
        )
    found, ps = find_loaded_model(ollama_base_url, model_name)
    if not found:
        return TestResult(
            passed=True,
            output=f'Model {model_name} not listed in /api/ps',
            details={
                'duration': result.get('duration'),
                'modality': result.get('modality'),
            },
            timestamp=get_timestamp(),
            usage=result.get('usage'),
        )
    return TestResult(
        passed=True, output=ps,
        metadata={
            'size': found['size'],
            'size_vram': found['size_vram'],
            'vram_percentage': round(100 * found['size_vram'] / found['size'], 2),
            'context_length': found['context_length'],
        },
        details={
            'duration': result.get('duration'),
            'modality': result.get('modality'),
        },
        timestamp=get_timestamp(),
        usage=result.get('usage'),
    )


def result_passed(result: TestResult):
    return result.passed is True or (
        isinstance(result.passed, (tuple, list)) and result.passed[0] == result.passed[1])


def result_complete_fail(result: TestResult):
    return result.passed is False or (
        isinstance(result.passed, (tuple, list)) and result.passed[0] == 0)


def chat_test(client: OpenAI, model_name: str, test):
    effort = test['chat'].get('reasoning_effort')
    effort = [effort] if effort is not None else ['none', 'low', 'medium', 'high']
    best = None
    for eff in effort:
        etest = test.copy()
        etest['chat'] = etest['chat'].copy()
        etest['chat']['reasoning_effort'] = eff
        try:
            res = chat_test_worker(client, model_name, etest)
        except TimeoutError:
            raise
        except Exception:
            if best is not None:
                return best
            raise
        if len(effort) > 1:
            res.details['reasoning_effort'] = eff
        if result_passed(res):
            return res
        best = best or res
        if (isinstance(best.passed, (tuple, list)) and isinstance(res.passed, (tuple, list)) and
                res.passed[0] > best.passed[0]):
            best = res
    return best


def chat_test_worker(client: OpenAI, model_name: str, test):
    result = chat_completion_with_usage(
        client,
        model_name,
        **test['chat'],
    )
    raw_answer = result['content']
    answer = extract_answer_from_reasoning(raw_answer)
    details = {'extracted_answer': answer,
               'duration': result.get('duration')}
    count = needed = 0
    for exp in test.get('present', []):
        needed += 1
        found = re.search(exp, answer)
        details[f'{exp} present'] = bool(found)
        if bool(found):
            count += 1
    for exp in test.get('absent', []):
        needed += 1
        found = re.search(exp, answer)
        details[f'{exp} absent'] = not bool(found)
        if not bool(found):
            count += 1
    found = re.search(
        r'['
        r'\U0001F300-\U0001F9FF'  # Misc symbols, emoticons, transport
        r'\U0001FA00-\U0001FAFF'  # Chess, shapes, symbols extended
        r'\U00002600-\U000027BF'  # Misc symbols, dingbats
        r'\U0001F000-\U0001F02F'  # Games
        r'\U0001F0A0-\U0001F0FF'  # Playing cards
        r'\uFE00-\uFE0F'          # Variation selectors
        r'\u2460-\u24FF'          # Circled letters
        r'\u2500-\u259F'          # Box drawing, block elements
        r'\u2190-\u21FF'          # Arrows
        r'\u2700-\u27BF'          # Stars, bullets, decorative marks
        r'\uFE0F'                 # Variation selector 16
        r'\u2610\u2611\u2612'     # Checkboxes
        r'\u2713\u2717\u2718'     # Check and cross marks
        r'\u25C9\u25CB\u25CF'     # Radio-button style bullets
        r'\u25B6\u25B7\u25BA'     # Decorative arrow bullets
        r'\u2022\u2023\u2043'     # Fancy bullets
        r']',
        answer,
        re.UNICODE,
    )

    details['Disallowed characters absent'] = not bool(found)
    needed += 1
    if not found:
        count += 1
    passed = [count, needed]
    return TestResult(
        passed=passed, output=raw_answer, details=details,
        timestamp=get_timestamp(),
        usage=result.get('usage'),
    )


def bash_test(client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str, test):  # noqa
    testtag = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d_%H%M%S_%f')
    commands = test['bash']
    start_commands = test.get('start', [])
    start_retry = test.get('start_retry', 0)
    stop_commands = test.get('stop', [])
    repdict = {
        '{model}': model_name,
        '{testtag}': testtag,
        '{ollamaurl}': ollama_base_url,
        '{dockerurl}': ollama_docker_url,
        '{hfmode}': 'true' if Config['hfmode'] else 'false',
        '{OPENAI_API_KEY}': os.environ.get('OPENAI_API_KEY', 'ollama'),
    }
    env = os.environ.copy()
    localenv = {str(k): str(repdict.get(v, v))
                for k, v in test.get('env', {}).items()}
    env.update(localenv)
    timeout = test.get('timeout', ClientKwargs.get('timeout', 300))
    output = ''
    needed = len(commands) + (1 if len(start_commands) > 0 else 0)
    count = 0
    command_details = []
    start = time.time()
    stop = False
    for retries in range(start_retry + 1):
        count = 0
        if retries:
            time.sleep(2 ** retries)
        for stage, cmds in [('start', start_commands), ('main', commands), ('stop', stop_commands)]:
            if stage != 'stop' and stop:
                continue
            for command in cmds:
                command_start = time.time()
                for k, v in repdict.items():
                    command = command.replace(k, v)
                try:
                    result = subprocess.run(
                        command, shell=True, capture_output=True, text=True,
                        env=env, cwd=test.get('cwd'), timeout=timeout,
                        encoding='utf8')
                    if stage in {'start'} and output:
                        output += ((result.stdout or '') + (result.stderr or ''))[:1024 * 1024]
                    elif stage in {'start', 'main'}:
                        output = ((result.stdout or '') + (result.stderr or ''))[:1024 * 1024]
                    return_code = result.returncode
                except Exception as exc:
                    if stage in {'start', 'main'}:
                        try:
                            output = (result.stdout or '') + (result.stderr or '')
                        except Exception:
                            output = ''
                        if len(output) > 65536:
                            output = output[:32768] + '\n...\n' + output[-32768:]
                        if isinstance(exc, subprocess.TimeoutExpired):
                            output += f'\nTimeout after {timeout} seconds'
                        else:
                            output += f'\nException {exc}'
                    return_code = None
                if stage == 'main':
                    command_details.append({
                        'command': command, 'return_code': return_code,
                        'duration': time.time() - command_start})
                if return_code != 0:
                    stop = stage
                    if stage in {'start', 'main'}:
                        output += f'\nReturn code {return_code}'
                    break
                if stage == 'main':
                    count += 1
        if not stop or stop != 'start':
            if stage != 'start' and len(start_commands):
                count += 1
            break
    answer = output if count >= needed - 1 else None
    if answer is None and len(output) > 65536:
        output = output[:32768] + '\n...\n' + output[-32768:]
    details = {}
    for exp in test.get('present', []):
        needed += 1
        if answer is None:
            continue
        found = re.search(exp, answer)
        details[f'{exp} present'] = bool(found)
        if bool(found):
            count += 1
    for exp in test.get('absent', []):
        needed += 1
        if answer is None:
            continue
        found = re.search(exp, answer)
        details[f'{exp} absent'] = not bool(found)
        if not bool(found):
            count += 1
    details.update({
        'extracted_answer': re.sub(
            r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])', '', (answer or '').strip()),
        'commands': json.dumps(command_details),
        'duration': time.time() - start})
    return TestResult(
        passed=[count, needed], output=output.strip(),
        details=details,
        timestamp=get_timestamp())


@register_test('basic_question', 'Basic question answering', version=1)
def test_basic_question(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    return chat_test(client, model_name, {
        'chat': {'messages': [{
            'role': 'user',
            'content': 'What is the capital of France? Answer with only the city name.',
        }]},
        'present': [r'(?i)\bparis\b'],
    })


@register_test('coding', 'Basic code generation')
def test_coding(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    system_prompt = (
        'You are a helpful assistant who never uses metaphors, slang, emojis, '
        'or decorative characters. You will answer only the questions asked, '
        'and not offer to do additional work. Your code is impeccably correct '
        'and carefully considered, using clear variable names and few to no '
        'comments.')
    prompt = (
        "Write a Python function called 'fibonacci' that takes an integer n "
        'and returns the nth Fibonacci number (0-indexed, so fibonacci(0)=0, '
        'fibonacci(1)=1, fibonacci(6)=8). Use iteration, not recursion. '
        'Return only the function with no explanation.')
    return chat_test(client, model_name, {
        'chat': {'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': prompt},
        ]},
        'present': [r'def fibonacci', r'return'],
    })


@register_test('python_argparse', 'Python argparse use', version=1)
def test_code_python_argparse(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    system_prompt = (
        'You are a helpful assistant who never uses metaphors, slang, emojis, '
        'or decorative characters. You will answer only the questions asked, '
        'and not offer to do additional work. Your code is impeccably correct '
        'and carefully considered, using clear variable names and few to no '
        'comments.')
    prompt = (
        'Is there a way to programmatically have the default in a python '
        'argparse help string without defining it in another statement?  That '
        "is, I have `parser.add_argument('command', nargs='?', "
        "default='create', choices=['create', 'list'],  help='Command. "
        'Defaults to "..."\')`, and I want that `...` to be taken from the '
        'specified default.')
    return chat_test(client, model_name, {
        'chat': {'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': prompt},
        ]},
        'present': [r'%\(default\)s'],
    })


@register_test('python_yaml', 'Python yaml library use', version=1)
def test_code_python_yaml(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    system_prompt = (
        'You are a helpful assistant who never uses metaphors, slang, emojis, '
        'or decorative characters. You will answer only the questions asked, '
        'and not offer to do additional work. Your code is impeccably correct '
        'and carefully considered, using clear variable names and few to no '
        'comments.')
    prompt = (
        'Write a Python program that uses pep 723 (inline script metadata) '
        'and argparse to take a yaml or json input file (as the first command '
        'line parameter), and output either yaml or json, either as compact '
        'as possible or nicely formatted; for instance, if outputting yaml, '
        'the compact form could deduplicate repeated data, but the nice '
        'formatting would not.')
    return chat_test(client, model_name, {
        'chat': {'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': prompt},
        ]},
        'present': [r'argparse', r'(?i)pyyaml', r'import yaml', r'safe_load', r'/// script'],
    })


@register_test('code_editing', 'Code editing', version=1)
def test_code_editing(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    system_prompt = (
        'You are a helpful assistant who never uses metaphors, slang, emojis, '
        'or decorative characters. You will answer only the questions asked, '
        'and not offer to do additional work. Your code is impeccably correct '
        'and carefully considered, using clear variable names and few to no '
        'comments.')
    prompt = (
        'Below is a program to test llm models and generate model cards. '
        'Modify the `basic_question` method to test for the capital of '
        'Canada rather than France.  Remember, more compact code with clear '
        'variables and few to no comments is preferred. Never use emojis, '
        'slang, or metaphors. Do not prefix variables or functions with '
        'underscores unless they are unused. Do not add separator comments. '
        'Do not add needless blank lines inside functions.  Show code changes '
        'less than 50 lines in git diff format, more than 100 lines as '
        'complete files.')
    src = open(os.path.realpath(__file__), encoding='utf-8').read()
    prompt += (
        f'\n\n##### File: {os.path.basename(__file__)}\n```' + '`python\n' +
        src.strip() + '\n`' + '```\n')
    return chat_test(client, model_name, {
        'chat': {'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': prompt},
        ]},
        'present': [r'diff', r'@@', r'\n\+'],
    })


@register_test('java_simple', 'Basic java question')
def test_java_simple(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    system_prompt = (
        'You are a helpful assistant who never uses metaphors, slang, emojis, '
        'or decorative characters. You will answer only the questions asked, '
        'and not offer to do additional work. Your code is impeccably correct '
        'and carefully considered.')
    prompt = (
        'In java I have a `java.util.LinkedHashMap`. What is the most '
        'efficient, compact way to get the 0-based index of a key within the '
        '`LinkedHashMap`?  Just show code to get the position, no '
        'commentary, and no need to show surrounding code.  That is, the '
        '`LinkedHashMap` might be `<string, string>`, and the keys could be '
        'in order alpha, beta, gamma, delta, epsilon, then I want, given a '
        'string, get the position, so delta would be 3.')
    return chat_test(client, model_name, {
        'chat': {'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': prompt},
        ]},
        'present': [r'new ArrayList', r'keySet', r'indexOf'],
    })


@register_test('javascript_dom', 'Javascript DOM events', version=1)
def test_javascript_dom(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    system_prompt = (
        'You are a helpful assistant who never uses metaphors, slang, emojis, '
        'or decorative characters. You will answer only the questions asked, '
        'and not offer to do additional work. Your code is impeccably correct '
        'and carefully considered, using clear variable names and few to no '
        'comments.')
    prompt = (
        'We have a webpage with an input element with the id "name_filter" '
        'and a table element with the id "summary". We want to show and hide '
        'rows in the body of the table (not the header) by toggling a '
        '"hidden" class on the row based on the contents of the filter input '
        'element. The first cell of the row contains a name. If the filter '
        'does not match (case-insensitively) a substring of the name in the '
        'cell, the row should be marked hidden. When the filter is empty, it '
        'matches everything and all rows do not have the hidden class. Write '
        'compact javascript to attach an appropriate event handler toggling '
        'the hidden class on table rows. Do not use any external libraries.')
    return chat_test(client, model_name, {
        'chat': {'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': prompt},
        ]},
        'present': [
            r'summary',
            r'name_filter',
            r'hidden',
            r'tbody',
        ],
    })


@register_test('embedding', 'Embedding generation support', category='embedding', version=1)
def test_embedding(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    sys.stdout.write('.')
    sys.stdout.flush()
    response = client.embeddings.create(
        model=model_name,
        input='The quick brown fox jumps over the lazy dog.',
    )
    vector = response.data[0].embedding
    dimensions = len(vector)
    has_nonzero = any(v != 0.0 for v in vector)
    results = [dimensions > 0, has_nonzero]
    passed = [len([r for r in results if r]), len(results)]
    if Config['hfmode']:
        return TestResult(
            passed=passed,
            output=f'Generated embedding with {dimensions} dimensions',
            metadata={'embedding_dimensions': dimensions},
            details={'has_nonzero_values': has_nonzero},
            timestamp=get_timestamp(),
        )
    found, _ = find_loaded_model(ollama_base_url, model_name)
    details: dict[str, Any] = {'has_nonzero_values': has_nonzero}
    if found:
        details.update({
            'size': found['size'],
            'size_vram': found['size_vram'],
            'vram_percentage': round(100 * found['size_vram'] / found['size'], 2),
            'context_length': found['context_length'],
        })
    return TestResult(
        passed=passed,
        output=f'Generated embedding with {dimensions} dimensions',
        metadata={
            'embedding_dimensions': dimensions,
        },
        details=details,
        timestamp=get_timestamp(),
    )


def embedding_corpus():
    """Git-tracked text files, chunked. Labels are repo-relative paths."""
    root = os.path.dirname(os.path.realpath(__file__))
    try:
        tracked = subprocess.check_output(
            ['git', '-C', root, 'ls-files', '-z']).decode('utf-8', 'replace')
    except (OSError, subprocess.CalledProcessError):
        return [], []
    texts, labels = [], []
    for rel in tracked.split('\0'):
        if not rel:
            continue
        ext = os.path.splitext(rel)[1].lower()
        name = os.path.basename(rel)
        if ext in {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.db', '.pyc'}:
            continue
        if ext not in {'.py', '.md', '.yaml', '.yml', '.txt', '.toml', '.json',
                       '.sh', '.cfg', '.ini', '.rst', '.vimrc', '.gitignore',
                       '.flake8'} and name not in {'Dockerfile', 'Modelfile'}:
            continue
        try:
            lines = open(os.path.join(root, rel), encoding='utf-8',
                         errors='ignore').read().splitlines()
        except OSError:
            continue
        if len(lines) < 5:
            continue
        for start in range(0, len(lines), 30):
            chunk = '\n'.join(lines[start:start + 40]).strip()
            if len(chunk) >= 80:
                texts.append(chunk)
                labels.append(rel)
    return texts, labels


def mrr_chance(group_sizes):
    """Expected MRR under random ranking, from same-file group sizes."""
    total = sum(group_sizes)
    if total <= 1:
        return 0.0
    expected = 0.0
    for group in group_sizes:
        if group <= 1:
            continue
        others, same = total - 1, group - 1
        value = 0.0
        for rank in range(1, others + 1):
            if rank - 1 > others - same:
                break
            p = (math.comb(others - same, rank - 1) / math.comb(others, rank - 1) *
                 same / (others - rank + 1))
            value += p / rank
        expected += group * value
    return expected / total


def embedding_metrics(vectors, labels):
    """MRR and exact pair AUC, both normalised to chance, then averaged."""
    arr = np.asarray(vectors, dtype=np.float64)
    norm = np.linalg.norm(arr, axis=1, keepdims=True)
    arr = arr / np.where(norm == 0, 1.0, norm)
    sims = arr @ arr.T
    dim = arr.shape[1]
    lab = np.asarray(labels)
    same_mask = lab[:, None] == lab[None, :]
    np.fill_diagonal(same_mask, False)
    # MRR: rank of the best same-file chunk, self excluded.
    masked = np.where(same_mask, sims, -np.inf)
    best = masked.max(axis=1)
    valid = np.isfinite(best)
    other = np.where(np.eye(len(lab), dtype=bool), -np.inf, sims)
    better = (other > best[:, None]).sum(axis=1)
    mrr = float(np.mean(1.0 / (better[valid] + 1))) if valid.any() else 0.0
    # Exact pair AUC via the Mann-Whitney rank-sum statistic.
    iu = np.triu_indices(len(lab), k=1)
    same_sims = sims[iu][same_mask[iu]]
    diff_sims = sims[iu][~same_mask[iu]]
    if same_sims.size == 0 or diff_sims.size == 0:
        return 0.0, 0.0, 0.0, dim
    order = np.argsort(np.concatenate([same_sims, diff_sims]), kind='stable')
    ranks = np.empty_like(order)
    ranks[order] = np.arange(1, order.size + 1)
    n1, n0 = same_sims.size, diff_sims.size
    auc = float((ranks[:n1].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))
    groups = {}
    for label in labels:
        groups[label] = groups.get(label, 0) + 1
    chance = mrr_chance(list(groups.values()))
    norm_mrr = (mrr - chance) / (1 - chance) if chance < 1 else 0.0
    norm_auc = (auc - 0.5) / 0.5
    return (norm_mrr + norm_auc) / 2, mrr, auc, dim


@register_test('embedding_quality', 'Embedding quality',
               category='embedding', version=1, requires='embedding')
def test_embedding_quality(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    sys.stdout.write('.')
    sys.stdout.flush()
    texts, labels = embedding_corpus()
    vectors = []
    for start in range(0, len(texts), 32):
        response = client.embeddings.create(model=model_name,
                                            input=texts[start:start + 32])
        vectors.extend(item.embedding for item in response.data)
    score, mrr, auc, dim = embedding_metrics(vectors, labels)
    return TestResult(
        passed=[1 if score > 0 else 0, 1],
        output=f'Embedding quality score {score:.3f}',
        score=score,
        details={
            'quality_score': round(score, 4),
            'embedding_dimensions': dim,
            'embedding_mrr': round(mrr, 4),
            'embedding_auc': round(auc, 4),
            'corpus_files': len(set(labels)),
            'corpus_chunks': len(labels),
        },
        timestamp=get_timestamp(),
    )


@register_test('vision', 'Image understanding', category='vision')
def test_vision(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    return chat_test(client, model_name, {
        'chat': {'messages': [{
            'role': 'user',
            'content': [
                {
                    'type': 'text',
                    'text': 'What color is this image? Answer with only the color name.',
                }, {
                    'type': 'image_url',
                    'image_url': {'url': f'data:image/png;base64,{generate_red_png_base64()}'},
                },
            ],
        }]},
        'present': [r'(?i)red'],
    })


@register_test('histology', 'Histology image understanding',
               category='vision', requires='vision')
def test_histology(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    img = base64.b64encode(open(os.path.join(os.path.dirname(
        __file__), 'model_card_test_image.png'), 'rb').read()).decode('utf-8')
    return chat_test(client, model_name, {
        'chat': {'messages': [{
            'role': 'user',
            'content': [
                {
                    'type': 'text',
                    'text': 'Describe the biology visible in this image.',
                }, {
                    'type': 'image_url',
                    'image_url': {'url': f'data:image/png;base64,{img}'},
                },
            ],
        }]},
        'present': [r'(?i)cell', r'(?i)nuclei'],
    })


@register_test('photo', 'Photo understanding', version=1, category='vision',
               requires='vision')
def test_photo(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    img = base64.b64encode(open(os.path.join(os.path.dirname(
        __file__), 'model_card_test_image2.png'), 'rb').read()).decode('utf-8')
    return chat_test(client, model_name, {
        'chat': {'messages': [{
            'role': 'user',
            'content': [
                {
                    'type': 'text',
                    'text': 'Describe what is in this photograph.  What color are the eyes?',
                }, {
                    'type': 'image_url',
                    'image_url': {'url': f'data:image/png;base64,{img}'},
                },
            ],
        }]},
        'present': [r'(?i)dog', r'(?i)(brindle|mix)', r'(?i)(hazel|brown)'],
    })


@register_test('geospatial_image', 'Geospatial understanding',
               category='vision', version=2, requires='vision')
def test_geospatial_image(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    img = base64.b64encode(open(os.path.join(os.path.dirname(
        __file__), 'model_card_test_image3.jpg'), 'rb').read()).decode('utf-8')
    return chat_test(client, model_name, {
        'chat': {'messages': [{
            'role': 'user',
            'content': [
                {
                    'type': 'text',
                    'text': 'Describe what is in this photograph in three sentences.',
                }, {
                    'type': 'image_url',
                    'image_url': {'url': f'data:image/jpeg;base64,{img}'},
                },
            ],
        }]},
        'present': [r'(?i)(road|street)'],
    })


@register_test(
    'geospatial_analysis', 'Geospatial image description for tools',
    category='vision', version=2, requires='vision')
def test_geospatial_analysis(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    img = base64.b64encode(open(os.path.join(os.path.dirname(
        __file__), 'model_card_test_image3.jpg'), 'rb').read()).decode('utf-8')
    return chat_test(client, model_name, {
        'chat': {'messages': [{
            'role': 'system',
            'content': [{
                'type': 'text',
                'text': 'You are an image analyst who describes images so that '
                'other tools know their contents.  You never use emojis, '
                'slang, or metaphors.',
            }],
        }, {
            'role': 'user',
            'content': [{
                'type': 'text',
                'text': 'Provide a complete and detailed description of the '
                'image in markdown format.  This may be a reduced scale '
                'version of the original image.',
            }, {
                'type': 'image_url',
                'image_url': {'url': f'data:image/jpeg;base64,{img}'},
            }],
        }]},
        'present': [r'(?i)(road|street)', r'(?i)(building|house)'],
    })


@register_test(
    'equation_analysis', 'Equation image to latex',
    category='vision', version=1, requires='vision')
def test_equation_analysis(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    img = base64.b64encode(open(os.path.join(os.path.dirname(
        __file__), 'model_card_test_image4.png'), 'rb').read()).decode('utf-8')
    return chat_test(client, model_name, {
        'chat': {'messages': [{
            'role': 'user',
            'content': [{
                'type': 'text',
                'text': 'Transcribe the mathematical formula in this image '
                'using standard LaTeX notation. Wrap the entire equation '
                'strictly inside $$ ... $$. Do not include any surrounding '
                'text, explanations, or code blocks. Return ONLY the string '
                'content between the dollar signs.',
            }, {
                'type': 'image_url',
                'image_url': {'url': f'data:image/jpeg;base64,{img}'},
            }],
        }]},
        'present': [r'P\^\{23\}', r'Delta', r'-1', r'\(t\)', r'f_', r'\$\$'],
    })


@register_test('tool_use', 'Tool use')
def test_tool_use(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    tools = [
        {
            'type': 'function',
            'function': {
                'name': 'get_weather',
                'description': 'Get the current weather for a location',
                'parameters': {
                    'type': 'object',
                    'properties': {
                        'city': {
                            'type': 'string',
                            'description': 'The city name',
                        },
                    },
                    'required': ['city'],
                },
            },
        },
    ]
    result = chat_completion_with_usage(
        client,
        model_name,
        messages=[{
            'role': 'user',
            'content': 'What is the current weather in London?',
        }],
        tools=tools,
    )
    if result['tool_calls'] and len(result['tool_calls']) > 0:
        tool_call = result['tool_calls'][0]
        function_name = tool_call['function']['name']
        arguments = tool_call['function']['arguments']
        passed = function_name == 'get_weather'
        return TestResult(
            passed=passed,
            output=f'Called {function_name} with arguments: {arguments}',
            details={
                'function_name': function_name,
                'arguments': arguments,
                'duration': result.get('duration'),
            },
            timestamp=get_timestamp(),
            usage=result.get('usage'),
        )
    content = result['content'] or '(no content)'
    return TestResult(
        passed=False, output=f'No tool call made. Response: {content}',
        timestamp=get_timestamp(),
    )


@register_test('temperature_variation', 'Response variation across temperatures')
def test_temperature_variation(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    prompt = ('List three types of fruit that are yellow; just give their '
              'names without commentary or numbering')
    temperatures = [0.0, 0.5, 1.0, 1.5]
    responses: dict[str, str] = {}
    usage = None
    duration = 0
    for temp in temperatures:
        result = chat_completion_with_usage(
            client,
            model_name,
            messages=[{'role': 'user', 'content': prompt}],
            temperature=temp,
            reasoning_effort='none',
            max_tokens=2048,
        )
        if result.get('duration') and duration is not None:
            duration += result['duration']
        else:
            duration = None
        raw_content = result['content']
        if result.get('usage'):
            if usage is None:
                usage = result['usage']
            else:
                for k in result['usage']:
                    usage[k] = usage.get(k, 0) + result['usage'][k]
        content = extract_answer_from_reasoning(raw_content)
        responses[str(temp)] = content
    output_lines = []
    for temp in temperatures:
        temp_key = str(temp)
        if temp_key in responses:
            output_lines.append(f'Temperature {temp_key}: {responses[temp_key]}')
    passed = len(responses) > 0
    return TestResult(
        passed=passed,
        output='\n'.join(output_lines),
        details={
            'responses': responses,
            'duration': duration,
        },
        timestamp=get_timestamp(),
        usage=usage,
    )


@register_test('knowledge_recency', 'Knowledge recency')
def test_knowledge_recency(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    system_prompt = (
        'You are a helpful assistant who never uses metaphors, slang, emojis, '
        'or decorative characters.  You will answer only the questions asked, '
        'and not offer to do additional work.')
    prompt = (
        'Is there an item to add to .pre-commit-config.yaml to prettify json '
        'files?  I really only want to prettify selected json files (like '
        'package.json).')
    return chat_test(client, model_name, {
        'chat': {'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': prompt},
        ]},
        'present': [r'pretty-format-json'],
    })


@register_test('knowledge_recency_2', 'Knowledge recency 2025')
def test_knowledge_recency_2(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    system_prompt = (
        'You are a helpful assistant who never uses metaphors, slang, emojis, '
        'or decorative characters.  You will answer only the questions asked, '
        'and not offer to do additional work.')
    prompt = (
        'On a Macintosh, after running a docker container, stopping, and '
        'removing it, is there a way to get docker desktop to release most of '
        'its memory usage (all containers are removed) from a command line '
        '(e.g., I am sshed into the Apple). All software is fully updated. I '
        'am looking for a temporary release of memory, knowing that it will '
        'grow again the next time I instantiate a container.')
    return chat_test(client, model_name, {
        'chat': {'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': prompt},
        ]},
        'present': [r'docker desktop restart'],
    })


@register_test('storytelling', 'Storytelling', skip=True, version=1, category='storytelling')
def test_storytelling(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    system_prompt = (
        'You are a creative storytelling agent.  Your stories are novel and '
        'detailed, avoiding tropes and emojis and using full sophisticated '
        'English.')
    prompt = (
        'Tell a detailed story, around 2000 words, told as if it is a '
        'journal of a diplomat traveling between outposts or settlements '
        'where her journal is mostly focused on how coffee, tea, or other '
        'invigorating drinks and their variations are served and only '
        'slightly about building a coalition for environmental policy.  There '
        'should be a gradual reveal that common culture results in success.')
    result = chat_completion_with_usage(
        client,
        model_name,
        messages=[
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': prompt},
        ],
    )
    raw_answer = result['content']
    answer = extract_answer_from_reasoning(raw_answer)
    has_words = 'espresso' in answer.lower() or 'brew' in answer.lower()
    word_length = len(answer.split())
    results = [has_words, 1000 < word_length < 3000]
    passed = [len([r for r in results if r]), len(results)]
    return TestResult(
        passed=passed, output=raw_answer,
        details={
            'has_key_words': has_words,
            'word_length': word_length,
            'extracted_answer': answer,
            'duration': result.get('duration')},
        timestamp=get_timestamp(),
        usage=result.get('usage'),
    )


def decision_questions():
    """The jev-format questions asked about each portfolio pair."""
    return {
        'verdict': {
            'type': 'choice',
            'instructions': 'Which portfolio better addresses the criterion?',
            'criteria': {
                'A': 'Portfolio A addresses the criterion better',
                'B': 'Portfolio B addresses the criterion better',
                'equivalent': 'Neither portfolio shows a clear advantage',
            },
        },
        'a_shows_skill_goals': {
            'type': 'noul',
            'instructions': 'Portfolio A states goals or mechanisms for developing '
                            'team member skills.',
        },
        'b_shows_skill_goals': {
            'type': 'noul',
            'instructions': 'Portfolio B states goals or mechanisms for developing '
                            'team member skills.',
        },
        'margin': {
            'type': 'score',
            'instructions': 'How much better is A than B on this criterion?',
            'criteria': [
                'B much better', 'B better', 'B slightly better', 'equivalent',
                'A slightly better', 'A better', 'A much better'],
        },
    }


def decision_probabilities(raw):
    """Normalize a jev probability distribution to a {str(level): float} dict."""
    if isinstance(raw, dict):
        return {str(key): float(value) for key, value in raw.items()}
    if isinstance(raw, list):
        return {str(item.get('value')): float(item['probability'])
                for item in raw if isinstance(item, dict) and 'probability' in item}
    return {}


def decision_post(base_url, model_name, state, questions, timeout, headers):
    """Ask one decision query and return the jev-format response.

    Tries the Ollama System One endpoint (/v1/systemone) first; if the server
    has no such endpoint, translates the questions to the OpenAI Decisions
    schema (/v1/decisions).
    """
    response = requests.post(
        f'{base_url}/v1/systemone', timeout=timeout, headers=headers,
        json={'model': model_name, 'state': state, 'questions': questions})
    if response.status_code != 404:
        if response.status_code >= 400:
            msg = (f'/v1/systemone returned {response.status_code}: '
                   f'{response.text[:500]}')
            raise RuntimeError(msg)
        return response.json()
    if 'not found' in response.text and 'model' in response.text.lower():
        msg = f'/v1/systemone returned 404: {response.text[:500]}'
        raise RuntimeError(msg)
    converted = []
    for name, question in questions.items():
        entry = {'name': name, 'instructions': question['instructions']}
        if question['type'] == 'noul':
            entry['type'] = 'predicate'
        elif question['type'] == 'choice':
            entry['type'] = 'choice'
            entry['choices'] = [{'value': key, 'description': value}
                                for key, value in question['criteria'].items()]
        else:
            entry['type'] = 'score'
            entry['levels'] = [{'label': str(idx), 'description': text}
                               for idx, text in enumerate(question['criteria'])]
        converted.append(entry)
    response = requests.post(
        f'{base_url}/v1/decisions', timeout=timeout, headers=headers,
        json={'model': model_name, 'input': json.dumps(state, indent=2),
              'questions': converted})
    if response.status_code >= 400:
        msg = (f'/v1/decisions returned {response.status_code}: '
               f'{response.text[:500]}')
        raise RuntimeError(msg)
    data = response.json()
    # OpenAI returns answers as an array; reshape them into the keyed jev form.
    data['answers'] = {answer['name']: answer
                       for answer in data.get('answers', []) if 'name' in answer}
    return data


def decision_parse(name, qtype, data):
    """Extract one answer in the expected jev format, or raise ValueError."""
    answers = data.get('answers')
    if not isinstance(answers, dict) or name not in answers:
        msg = f'no jev answer for {name}'
        raise ValueError(msg)
    answer = answers[name]
    if not isinstance(answer, dict):
        msg = f'answer for {name} is not a jev object'
        raise ValueError(msg)
    atype = answer.get('type')
    if atype == 'refusal':
        msg = f'refusal for {name}'
        raise ValueError(msg)
    if qtype == 'noul':
        if atype not in ('noul', 'predicate'):
            msg = f'answer for {name} has type {atype}, expected noul'
            raise ValueError(msg)
        value = answer.get('noul', answer.get('probability'))
        if not isinstance(value, (int, float)) or not 0 <= value <= 1:
            msg = f'answer for {name} has no valid noul probability'
            raise ValueError(msg)
        return {'noul': float(value), 'confidence': answer.get('confidence')}
    if qtype == 'choice':
        if atype != 'choice':
            msg = f'answer for {name} has type {atype}, expected choice'
            raise ValueError(msg)
        probabilities = decision_probabilities(answer.get('probabilities'))
        if answer.get('choice') not in probabilities:
            msg = f'answer for {name} has no valid choice distribution'
            raise ValueError(msg)
        return {'choice': answer['choice'],
                'probabilities': probabilities,
                'confidence': answer.get('confidence')}
    if atype != 'score':
        msg = f'answer for {name} has type {atype}, expected score'
        raise ValueError(msg)
    score = answer.get('score')
    if not isinstance(score, (int, float)):
        msg = f'answer for {name} has no valid score'
        raise ValueError(msg)
    return {'score': float(score),
            'probabilities': decision_probabilities(answer.get('probabilities')),
            'confidence': answer.get('confidence')}


def decision_score(qtype, expected, parsed):
    """Score one parsed jev answer from 0 to 1 against its expected outcome."""
    def linear(value, low, high):
        if high <= low:
            return 1.0 if value >= high else 0.0
        return min(1.0, max(0.0, (value - low) / (high - low)))

    if qtype == 'noul':
        threshold = expected.get('threshold', 0.9)
        value = parsed['noul'] if expected['true'] else 1 - parsed['noul']
        return linear(value, 0.5, threshold)
    if qtype == 'choice':
        if parsed['choice'] != expected['mode']:
            return 0.0
        p = parsed['probabilities'][parsed['choice']]
        if 'min_p' in expected:
            return linear(p, 0.5, expected['min_p'])
        return linear(1 - p, 0, 1 - expected['max_p'])
    low, high = expected['range']
    score = parsed['score']
    if score < low:
        return linear(score, 0, low)
    if score > high:
        return linear(6 - score, 0, 6 - high)
    return 1.0


@register_test('decision', 'Decision endpoint support', category='decision',
               version=0)
def test_decision(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    headers = {}
    if os.environ.get('OPENAI_API_KEY'):
        headers['Authorization'] = f'Bearer {os.environ["OPENAI_API_KEY"]}'
    try:
        start = time.time()
        data = decision_post(
            ollama_base_url, model_name, DECISION_PROBE_STATE,
            DECISION_PROBE_QUESTIONS, max(ClientKwargs.get('timeout', 300), 60),
            headers)
        parsed = decision_parse('has_fox', 'noul', data)
        usage = data.get('usage') or {}
        return TestResult(
            passed=True,
            output=f"Decision answer: noul={parsed['noul']:.4f}",
            details={'noul': parsed['noul'], 'duration': time.time() - start},
            timestamp=get_timestamp(),
            usage={'prompt_tokens': usage.get('input_tokens') or 0,
                   'completion_tokens': usage.get('output_tokens') or 0,
                   'total_tokens': (usage.get('input_tokens') or 0) +
                                   (usage.get('output_tokens') or 0)},
        )
    except Exception as exc:
        return TestResult(
            passed=False, output=f'Error: {exc}', timestamp=get_timestamp())


@register_test('decision_quality', 'Decision quality', category='decision',
               version=0, requires='decision')
def test_decision_quality(
    client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
) -> TestResult:
    headers = {}
    if os.environ.get('OPENAI_API_KEY'):
        headers['Authorization'] = f'Bearer {os.environ["OPENAI_API_KEY"]}'
    timeout = max(ClientKwargs.get('timeout', 300), 60)
    usage = {'input_tokens': 0, 'output_tokens': 0}
    details: dict[str, Any] = {}
    lines = []
    scores = []
    for spec in DECISION_PAYLOADS:
        questions = decision_questions()
        # Each question is an independent query against the shared state.
        for name, question in questions.items():
            label = f'{spec["name"]}/{name}'
            entry: dict[str, Any] = {'expected': spec['expected'][name]}
            try:
                start = time.time()
                data = decision_post(
                    ollama_base_url, model_name, spec['state'], {name: question},
                    timeout, headers)
                parsed = decision_parse(name, question['type'], data)
                for key in ('input_tokens', 'output_tokens'):
                    usage[key] += (data.get('usage') or {}).get(key) or 0
                entry.update(parsed)
                entry['subscore'] = decision_score(question['type'],
                                                   entry['expected'], parsed)
                entry['duration'] = time.time() - start
            except Exception as exc:
                entry['error'] = str(exc)
                entry['subscore'] = 0.0
            details[label] = entry
            scores.append(entry['subscore'])
            lines.append(f'{label}: {entry["subscore"]:.2f}')
    score = sum(scores) / len(scores) if scores else 0.0
    # Passing measures the capability to answer in jev format, not quality;
    # the score carries the quality.  A model that answers every question is
    # recorded as passed even if its score is low.
    answered = len(details) - sum('error' in entry for entry in details.values())
    return TestResult(
        passed=[1 if answered == len(scores) else 0, 1],
        output=('\n'.join(lines + [f'answered: {answered}/{len(scores)}']) +
                f'\nDecision quality score {score:.3f}'),
        score=score,
        details={**details, 'answered_questions': f'{answered}/{len(scores)}'},
        timestamp=get_timestamp(),
        usage={
            'prompt_tokens': usage['input_tokens'],
            'completion_tokens': usage['output_tokens'],
            'total_tokens': usage['input_tokens'] + usage['output_tokens'],
        },
    )


def get_metadata_table(metadata: dict[str, Any]) -> list[tuple[str, Any]]:
    parameter_count_display = (
        f"{metadata['parameter_count']:,}"
        if metadata['parameter_count']
        else 'unknown'
    )
    context_length_display = (
        f"{metadata['context_length']:,}"
        if metadata['context_length']
        else 'unknown'
    )
    families_display = (
        ', '.join(metadata['families']) if metadata['families'] else 'none'
    )
    min_pixel_display = (
        f'{int(metadata["min_pixels"] ** 0.5):,}' if metadata.get('min_pixels') else '')
    max_pixel_display = (
        f'{int(metadata["max_pixels"] ** 0.5):,}' if metadata.get('max_pixels') else '')
    mod_str = metadata['modified_at']
    try:
        mod_str = get_timestamp(mod_str)
    except Exception:
        pass
    rows = [
        ('Name', metadata['name']),
        ('Source', metadata['source']),
        ('Family', metadata['family']),
        ('Families', families_display),
        ('Format', metadata['format']),
        ('Parameter Size', metadata['parameter_size']),
        ('Parameter Count', parameter_count_display),
        ('Vision Min Size', min_pixel_display),
        ('Vision Max Size', max_pixel_display),
        ('Model Context Length', context_length_display),
        ('Quantization', metadata['quantization']),
        ('Vision (metadata)', 'yes' if metadata['has_vision'] else 'no'),
        ('Tool Use (metadata)', 'yes' if metadata['has_tool'] else 'no'),
        ('Reasoning (metadata)', 'yes' if metadata['has_reasoning'] else 'no'),
        ('Embedding (metadata)', 'yes' if metadata['has_embedding'] else 'no'),
        ('Decision (metadata)', 'yes' if metadata.get('has_decision') else 'no'),
        ('Modified', mod_str),
    ]
    return rows


def format_metadata_table(metadata: dict[str, Any]) -> str:
    rows = get_metadata_table(metadata)
    lines = ['| Property | Value |', '|---|---|']
    for prop, value in rows:
        lines.append(f'| {prop} | {value} |')
    return '\n'.join(lines)


def escape_markdown(text, maxlen=None, always=False):
    if isinstance(text, (int, float)):
        return text
    text = str(text)
    if re.search(
            r'(?:[\*_`\[\]()]|[#\-=]+(?=\s|$)|[>+]|(?:\r?\n){2,}|\>\s+.*|[`]{1,3}|[\\]{1,2}|\!\[[^\]]*\]\([^)]*\)|\[[^\]]*\]\([^)]*\))',  # noqa
            text, re.VERBOSE | re.MULTILINE) is None and not always:
        return text
    needed = 3
    while ('`' * needed) in text:
        needed += 1
    if maxlen and len(text) > maxlen:
        text = text[:maxlen] + '...'
    text = '\n' + ('`' * needed) + '\n' + text + '\n' + ('`' * needed) + '\n'
    return text


def passed_to_status(passed):
    if passed is True or (isinstance(passed, (tuple, list)) and passed[0] == passed[1]):
        return 'PASSED'
    if passed is False:
        return 'Failed'
    if isinstance(passed, (tuple, list)):
        return f'{passed[0]}/{passed[1]}'
    return 'Unknown'


def format_test_result(test_def: TestDefinition, result: TestResult) -> str:
    truncated_output = result.output
    if len(truncated_output) > 1000:
        truncated_output = (
            truncated_output[:1000] +
            f'\n... (truncated, {len(result.output)} total characters)'
        )
    lines = [
        f'### {test_def.description}',
        f'**Test**: `{test_def.name}`',
        f'**Result**: {passed_to_status(result.passed)}',
    ]
    if result.timestamp:
        lines.append(
            f'**Completed**: {result.timestamp}')
    if result.usage:
        if result.usage.get('prompt_tokens'):
            lines.append(f'**Prompt Tokens**: {result.usage["prompt_tokens"]}')
        if result.usage.get('completion_tokens'):
            lines.append(f'**Response Tokens**: {result.usage["completion_tokens"]}')
    if 'duration' in result.details:
        lines.append(
            '**Duration**: '
            f"{result.details['duration']:4.2f}s")
    lines.append('**Output**:')
    lines.append(fence_code_block(truncated_output))
    display_details = {
        k: v
        for k, v in (list(result.metadata.items()) + list(result.details.items()))
        if k != 'duration' and v is not None
    }
    if display_details:
        lines.append('**Details**:')
        for key, value in display_details.items():
            lines.append(f'- {key}: {escape_markdown(value, 1000)}')
    return '\n'.join(lines)


def result_record(
    metadata: dict[str, Any],
    test_results: list[tuple[TestDefinition, TestResult]],
) -> dict[str, Any]:
    return {
        'metadata': metadata,
        'tests': [
            {'name': test_def.name, 'description': test_def.description,
             'result': asdict(result)}
            for test_def, result in test_results
        ],
    }


def load_existing_results(path: str | None) -> dict[str, TestResult]:
    if not path or not os.path.exists(path):
        return {}, {}
    try:
        with open(path, encoding='utf-8') as f:
            text = f.read()
        match = re.search(r'\n## Result JSON\n```json\n(.*?)\n```\s*$', text, re.S)
        record = json.loads(match.group(1)) if match else {}
    except Exception:
        return {}, {}
    results = {}
    for entry in record.get('tests', []):
        data = entry.get('result') or {}
        if entry.get('name'):
            if (entry['name'] == 'embedding' and
                    not record.get('metadata', {}).get('has_embedding')):
                data['passed'] = False
                data['output'] = 'Error: Error code: 501'
            results[entry['name']] = TestResult(
                version=data.get('version', 0), passed=data.get('passed'),
                output=data.get('output', ''),
                metadata=data.get('metadata') or {},
                timestamp=data.get('timestamp'),
                details=data.get('details') or {},
                score=data.get('score'),
                usage=data.get('usage'))
    return record.get('metadata'), results


def get_timestamp(val=None):
    if not val:
        return datetime.datetime.now(datetime.timezone.utc).strftime(
            '%Y-%m-%d %H:%M:%S UTC')
    tval = dateutil.parser.parse(val)
    if tval.tzinfo is None:
        tval = tval.replace(tzinfo=datetime.timezone.utc)
    return tval.astimezone(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')


def generate_report(
    metadata: dict[str, Any],
    test_results: list[tuple[TestDefinition, TestResult]],
) -> str:
    sections = [
        f"# Model Card: {metadata['name']}",
        f'Generated: {get_timestamp()}',
        '## Metadata',
        format_metadata_table(metadata),
    ]
    next_metadata = len(sections)
    if test_results:
        sections.append('## Test Results')
        sections.append('| Test | Result | Duration | Tokens |')
        sections.append('|---|---|---:|---:|')
        for test_def, result in test_results:
            if result is None:
                continue
            status = passed_to_status(result.passed)
            duration = result.details.get('duration') or 0
            sections.append(
                f'| {test_def.description} | {status} | {duration:4.2f}s | '
                f'{result.usage["completion_tokens"] if result.usage else ""} |',
            )
        for test_def, result in test_results:
            if result is None:
                continue
            sections.append(format_test_result(test_def, result))
            if result.metadata:
                for k, v in result.metadata.items():
                    k_str = str(k).replace('_', ' ').title()
                    v_str = (f'{v:,}' if (isinstance(v, int) or
                             (isinstance(v, float) and v.is_integer()))
                             else v)
                    sections[next_metadata:next_metadata] = [f'| {k_str} | {v_str} |']
                    next_metadata += 1
    sections.extend([
        '## Result JSON',
        '```json',
        json.dumps(result_record(metadata, test_results), indent=2, default=str),
        '```',
    ])
    return '\n'.join(sections) + '\n'


def order_tests(test_defs: list[TestDefinition]) -> list[TestDefinition]:
    """Stably order tests so required tests come before their dependents."""
    by_name = {td.name: td for td in test_defs}
    ordered: list[TestDefinition] = []
    placed: set[str] = set()
    visiting: set[str] = set()

    def place(td: TestDefinition) -> None:
        if td.name in placed or td.name in visiting:
            return
        visiting.add(td.name)
        required = by_name.get(td.requires) if td.requires else None
        if required:
            place(required)
        visiting.discard(td.name)
        placed.add(td.name)
        ordered.append(td)

    for td in test_defs:
        place(td)
    return ordered


def ordered_summary_tests(summary) -> list[str]:
    """Summary tests in run order, then collected-only tests in seen order."""
    seen = set(summary['tests'])
    tests = [td.name for td in order_tests(TEST_REGISTRY) if td.name in seen]
    tests += [t for t in summary['tests'] if t not in set(tests)]
    return tests


def requirement_met(
    test_def: TestDefinition,
    results: list[tuple[TestDefinition, TestResult]],
    prior_results: dict[str, TestResult] | None,
) -> bool:
    """True when the test's required test exists and passed.

    A result from the current run takes precedence over a recorded result
    from a previous run.
    """
    if not test_def.requires:
        return True
    current = {td.name: result for td, result in results}
    result = current.get(test_def.requires) or (prior_results or {}).get(
        test_def.requires)
    return result is not None and result_passed(result)


def run_tests(
    client: OpenAI,
    model_name: str,
    ollama_base_url: str,
    ollama_docker_url: str,
    test_names: list[str] | None,
    save_progress: Callable[[list[tuple[TestDefinition, TestResult]]], None] | None = None,
    raise_errors: bool = False,
    require_first_load: bool = False,
    prior_results: dict[str, TestResult] | None = None,
) -> list[tuple[TestDefinition, TestResult]]:
    if prior_results:
        hidden = hidden_test_names()
        prior_results = {
            name: result for name, result in prior_results.items()
            if name not in hidden}
    results = []
    for test_def in order_tests([
            td for td in TEST_REGISTRY
            if test_names is None or td.name in test_names]):
        if not requirement_met(test_def, results, prior_results):
            current = {td.name: result for td, result in results}
            req_result = current.get(test_def.requires) or (
                prior_results or {}).get(test_def.requires)
            if req_result is None:
                # The required test was not run and has no recorded result.
                sys.stderr.write(
                    f'Skipping test: {test_def.name} '
                    f'(requires unrecorded test {test_def.requires})\n')
                continue
            result = TestResult(
                passed=False,
                output=f'Required test {test_def.requires} failed',
                timestamp=get_timestamp())
            sys.stderr.write(
                f'Skipping test: {test_def.name} '
                f'(required test {test_def.requires} failed)\n')
        else:
            sys.stderr.write(f'Running test: {test_def.name} ')
            sys.stderr.flush()
            start = time.time()
            try:
                result = test_def.run(
                    client, model_name, ollama_base_url, ollama_docker_url)
            except Exception as exc:
                result = TestResult(passed=False, output=f'Error: {exc}',
                                    timestamp=get_timestamp())
                if test_def.name == 'first_load' and require_first_load:
                    return None
                if raise_errors:
                    raise
            elapsed = time.time() - start
            if not result.details.get('duration', 0):
                result.details['duration'] = elapsed
            sys.stderr.write(
                f' {passed_to_status(result.passed)} ({elapsed:4.2f}s)\n')
        result.version = test_def.version
        results.append((test_def, result))
        if save_progress:
            save_progress(results)
    return results


def list_models(ollama_base_url: str) -> list[str]:
    response = requests.get(f'{ollama_base_url}/api/tags', timeout=30)
    response.raise_for_status()
    return [m['name'] for m in response.json().get('models', [])]


def safe_filename(model_name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', model_name)
    name = name.rstrip(' .')
    return name or 'model'


def restart_command(cmd):
    if not cmd:
        return
    # try
    # 'pkill -f "[o]llama" || true; nohup ollama serve >/dev/null 2>&1 &
    #   sleep 5'
    # "taskkill /F /IM ollama.exe >NUL & ollama ls >NUL"
    subprocess.check_call(cmd, shell=True, start_new_session=True)


def write_text_atomic(path: str, text: str) -> None:
    temp_path = f'{path}.tmp'
    interrupted = False
    old_handler = signal.getsignal(signal.SIGINT)

    def handle_sigint(signum, frame):
        nonlocal interrupted
        interrupted = True

    try:
        signal.signal(signal.SIGINT, handle_sigint)
        with open(temp_path, 'w', encoding='utf-8', newline='') as f:
            f.write(text)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        for retries in range(5, -1, -1):
            try:
                os.replace(temp_path, path)
                break
            except PermissionError:
                if not retries:
                    raise
                time.sleep(5)
    except BaseException:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
        raise
    finally:
        signal.signal(signal.SIGINT, old_handler)
    if interrupted:
        raise KeyboardInterrupt


def add_to_summary(summary, model, metadata, test_results):
    if 'models' not in summary:
        summary['models'] = {}
        summary['columns'] = []
        summary['tests'] = []
    if model in summary['models']:
        return
    hidden = hidden_test_names()
    meta_col = dict(get_metadata_table(metadata))
    for col in meta_col:
        if col not in summary['columns']:
            summary['columns'].append(col)
    summary['models'][model] = {'metadata': meta_col, 'tests': {}}
    for test_name, result in test_results.items():
        if test_name in hidden:
            continue
        if test_name not in summary['tests']:
            summary['tests'].append(test_name)
        if result.metadata:
            for k, v in result.metadata.items():
                k_str = str(k).replace('_', ' ').title()
                v_str = (f'{v:,}' if (isinstance(v, int) or
                         (isinstance(v, float) and v.is_integer()))
                         else v)
                if k_str not in summary['columns']:
                    summary['columns'].append(k_str)
                summary['models'][model]['metadata'][k_str] = v_str
        summary['models'][model]['tests'][test_name] = {
            'status': passed_to_status(result.passed),
            'duration': f'{result.details.get("duration") or 0:4.2f}s',
            'tokens': result.usage['completion_tokens'] if result.usage else '',
            'output': result.details.get('extracted_answer') or result.output,
            'timestamp': result.timestamp,
            'score': result.score,
        }


def int_from_val(val):
    try:
        return int(str(val).replace(',', ''))
    except Exception:
        return 0


def covered_by(model, summary):
    mcl = max(int_from_val(model['metadata'].get('Model Context Length')),
              int_from_val(model['metadata'].get('Context Length')))
    me = int_from_val(model['metadata'].get('Embedding Dimensions'))
    for check in summary['models'].values():
        if check == model:
            continue
        ccl = max(int_from_val(check['metadata'].get('Model Context Length')),
                  int_from_val(check['metadata'].get('Context Length')))
        if mcl > ccl:
            continue
        if me > int_from_val(check['metadata'].get('Embedding Dimensions')):
            continue
        sval = []
        stime = []
        cval = []
        ctime = []
        for t in summary['tests']:
            if t not in model['tests']:
                continue
            s = model['tests'][t].get('status', '')
            st = model['tests'][t].get('duration', '')
            c = check['tests'].get(t, {}).get('status', 'Failed')
            ct = check['tests'].get(t, {}).get('duration', '')
            sval.append(1 if s == 'PASSED' else 0 if s == 'Failed' else
                        int(s.split('/')[0]) / int(s.split('/')[1]))
            cval.append(1 if c == 'PASSED' else 0 if c == 'Failed' else
                        int(c.split('/')[0]) / int(c.split('/')[1]))
            stime.append(10000 if not st else float(st[:-1]))
            ctime.append(10000 if not ct else float(ct[:-1]))
        if any(sval[idx] == 1 and cval[idx] != 1 for idx in range(len(sval))):
            continue
        if not any(sval[idx] != 1 and cval[idx] == 1 for idx in range(len(sval))):
            if any(sval[idx] > cval[idx] for idx in range(len(sval))):
                continue
        if any(sval[idx] == 1 and max(1, stime[idx]) * 1.5 < ctime[idx]
               for idx in range(len(sval))):
            continue
        return check['metadata']['Name']
    return ''


def model_rank(model, summary, category=None):
    passed = 0
    score_sum = 0.0
    ptime = 0.0
    sval = []
    stime = []

    for t in summary['tests']:
        if t not in model.get('tests', {}):
            continue

        test_def = next((td for td in TEST_REGISTRY if td.name == t), None)
        if test_def is None:
            test_cat = 'unspecified'
        else:
            test_cat = (test_def.category or 'unspecified')

        # Handle category filtering
        if category is not None and category != '':
            if test_cat == 'base':  # base goes to all
                if category != 'all':
                    continue  # Skip base unless specifically requesting 'all'
            elif category != 'all' and test_cat != category:
                continue  # Only include tests in the requested category (except for 'all')

        test = model['tests'][t]
        s = test.get('status', '')
        sc = 1.0 if s == 'PASSED' else (0.0 if s == 'Failed'
                                        else int(s.split('/')[0]) / int(s.split('/')[1]))
        sval.append(sc)
        st = test.get('duration', '')
        stime.append(10000 if not st else float(st[:-1]))
        if test.get('score') is not None:
            score_sum += test['score']
        if sc == 1.0:
            passed += 1
            ptime += stime[-1]
    return (-passed, -score_sum, ptime, -sum(sval), sum(stime))


def rank_all_models(summary) -> list[str]:
    category_set = set()
    for td in TEST_REGISTRY:
        if td.skip == 'hide':
            continue
        cat = td.category or 'unspecified'
        if cat != 'base':
            category_set.add(cat)
    active_categories = sorted(category_set)  # deterministic ordering
    model_names = list(summary['models'].keys())
    n_models = len(model_names)
    if n_models == 0:
        return []
    overall_scores = {mname: model_rank(summary['models'][mname], summary, None)
                      for mname in model_names}
    sorted_by_overall = sorted(model_names, key=lambda m: overall_scores[m])
    all_ranks = {m: idx for idx, m in enumerate(sorted_by_overall)}
    cat_ranks = {}  # cat -> {mname: rank}
    for cat in active_categories:
        scores = {}
        for mname in model_names:
            score_tuple = model_rank(summary['models'][mname], summary, cat)
            scores[mname] = score_tuple
        sorted_by_cat = sorted(scores.keys(), key=lambda m: scores[m])
        cat_ranks[cat] = {m: idx for idx, m in enumerate(sorted_by_cat) if scores[m][0]}
    tuples_with_models = []
    for mname in model_names:
        all_rank = all_ranks.get(mname, n_models)
        entry_list: list[int] = [all_rank]
        for cat in active_categories:
            cat_rank = cat_ranks[cat].get(mname, n_models)  # worst if not in category
            entry_list.append((cat_rank * 2) + 1)

        original_all_rank = all_rank
        entry_list.sort()
        entry_list.append(original_all_rank)
        tuples_with_models.append((tuple(entry_list), mname))
    tuples_with_models.sort(key=lambda x: x[0])
    return [m for _, m in tuples_with_models]


def summary_table(summary, models):
    models = set(models or [])
    known = {t.name: t.description for t in TEST_REGISTRY}
    tests = ordered_summary_tests(summary)
    cols = list(summary['columns'])
    rows = []
    for t in tests:
        cols += [f'{known.get(t, t)}', 'Duration', 'Score', 'Tokens']
    cols += ['Covered', 'Present', 'Rank']
    sorted_models = rank_all_models(summary)
    for idx, mname in enumerate(sorted_models):
        model = summary['models'][mname]
        row = [model['metadata'].get(col, '') for col in summary['columns']]
        for t in tests:
            tval = model['tests'].get(t, {})
            score = tval.get('score')
            score_str = '' if score is None else f'{score:.5f}'.rstrip('0').rstrip('.')
            row += [tval.get('status', ''), tval.get('duration', ''),
                    score_str, tval.get('tokens', '')]
        row.append(covered_by(model, summary))
        row.append('' if Config['hfmode'] else (
            'Yes' if model['metadata']['Name'] in models else ''))
        row.append(str(idx + 1))
        rows.append(row)
    # Get rid of columns with all identical values
    for idx in range(len(cols) - 1, -1, -1):
        if len({r[idx] for r in rows}) != 1 or rows[0][idx] == 'PASSED':
            continue
        for r in rows:
            r[idx:idx + 1] = []
        cols[idx:idx + 1] = []
    return cols, rows


def inline_asset(path):
    url = 'https://cdn.jsdelivr.net/npm/tablesort@5.7.1/' + path
    is_css = path.endswith('.css')
    try:
        response = requests.get(url, timeout=30)
        response.raise_for_status()
        if is_css:
            return f'<style>\n{response.text}\n</style>'
        if '</' not in response.text:
            return f'<script>\n{response.text}\n</script>'
    except requests.exceptions.RequestException:
        pass
    if is_css:
        return f'<link rel="stylesheet" href="{url}">'
    return f'<script src="{url}"></script>'


def create_summary_html(timestamp, cols, rows):
    name_filter = '</br><input id="name_filter"/>'
    th_cells = ''.join(
        f'<th>{html.escape(str(c)) + ("" if idx else name_filter)}</th>'
        for idx, c in enumerate(cols))
    th_cells += '<th data-sort-method="none"></th>'
    tr_rows = ''.join(
        '<tr>' + ''.join(f'<td>{html.escape(str(r))}</td>' for r in row) + '<td></td></tr>'
        for row in rows
    )
    return """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Model Card Summary</title>
""" + inline_asset('tablesort.css') + """
  <style>
    html, body {
      height: 100%;
      margin: 0;
    }
    body {
      display: flex;
      flex-direction: column;
    }
    .header-wrap {
      padding: 10px;
    }
    .header-wrap h1,
    .header-wrap p {
      margin: 0;
    }
    .table-wrap {
      flex: 1 1 auto;
      min-height: 0;
      overflow: auto;
      padding: 0;
    }
    table {
      border-collapse: separate;
      border-spacing: 0;
      counter-reset: row-number;
    }
    tbody tr {
      counter-increment: row-number;
    }
    th, td {
      border-left: 0 transparent;
      border-top: 0 transparent;
      border-right: 1px solid;
      border-bottom: 1px solid;
      padding: 0 3px;
    }
    table thead th {
      position: sticky !important;
      top: 0;
      z-index: 20;
      background-color: Canvas;
      border-top: 1px solid;
    }
    table thead th:first-child,
    table tbody td:first-child,
    table tbody th:first-child {
      position: sticky !important;
      left: 0;
      z-index: 10;
      background-color: Canvas;
      border-left: 1px solid;
    }
    table thead th:first-child {
      z-index: 30;
    }
    td:last-child::before {
      content: counter(row-number);
    }
    tr.hidden {
      display: none;
    }
  </style>
""" + inline_asset('dist/tablesort.min.js') + """
""" + inline_asset('dist/sorts/tablesort.number.min.js') + """
</head>
""" + f"""
<body>
  <div class="header-wrap">
    <h1>Model Card Summary</h1>
    <p>Generated: {html.escape(timestamp)}</p>
  </div>
  <div class="table-wrap">
    <table id="summary">
      <thead><tr>{th_cells}</tr></thead>
      <tbody>{tr_rows}</tbody>
    </table>
  </div>
""" + """
  <script>
    new Tablesort(document.getElementById('summary'), { descending: false });
    ['click', 'keydown', 'mousedown'].forEach(evt => {
      document.getElementById('name_filter').addEventListener(evt, e => e.stopPropagation());
    });
    document.getElementById('name_filter').addEventListener('input', function() {
      const filter = this.value.toLowerCase();
      document.querySelectorAll('#summary tbody tr').forEach(row => {
        const nameCell = row.cells[0];
        const name = nameCell.textContent.toLowerCase();
        row.classList.toggle('hidden', !name.includes(filter));
      });
    });
  </script>
</body>
</html>
"""


def create_summary(summary_path, output_dir, summary, models):
    timestamp = get_timestamp()
    cols, rows = summary_table(summary, models)
    if summary_path.endswith('.html'):
        record = create_summary_html(timestamp, cols, rows)
    else:
        sections = [
            '---',
            'cssclasses: scrollable-table',
            '---',
            '# Model Card Summary',
            f'Generated: {timestamp}',
            '',
        ]
        sections.append('| ' + ' | '.join(cols) + ' |')
        sections.append('|' + '---|' * len(cols))
        for row in rows:
            sections.append('| ' + ' | '.join([str(r) for r in row]) + ' |')
        record = '\n'.join(sections) + '\n'
    out_path = (summary_path if os.path.dirname(summary_path) or
                not os.path.isdir(output_dir) else os.path.join(output_dir, summary_path))
    with open(out_path, 'w', encoding='utf-8', newline='') as f:
        f.write(record)


def create_report(report_spec, output_dir, summary):
    timestamp = get_timestamp()
    sections = [
        '# Test Report',
        f'Generated: {timestamp}',
        '',
    ]
    only = None
    report_path = report_spec.split(',', 1)[0]
    if ',' in report_spec:
        only = report_path.split(',')[1:]
    for t in ordered_summary_tests(summary):
        if only and t not in only:
            continue
        found = {}
        for m in summary['models'].values():
            if t not in m['tests']:
                continue
            mt = m['tests'].get(t)
            if (not mt or not mt['output'] or
                    not isinstance(mt['output'], str) or
                    mt['status'] != 'PASSED'):
                continue
            val = mt['output']
            dur = mt['duration']
            if val not in found:
                found[val] = []
            found[val].append((float(dur[:-1]) if dur else 9999, dur,
                               mt['timestamp'], m['metadata']['Name']))
            found[val].sort()
        if not len(found):
            continue
        sections.append(f'## {t}')
        for _, k, f in sorted((f[0][0], k, f) for k, f in found.items()):
            for _, dur, timestamp, mn in f:
                esc_name = mn.replace('.', '\\.')
                sections.append(f'- **{esc_name}** ({dur} - {timestamp})')
            sections.append(escape_markdown(k, always=True).strip())
    record = '\n'.join(sections) + '\n'
    out_path = (report_path if os.path.dirname(report_path) or
                not os.path.isdir(output_dir) else os.path.join(output_dir, report_path))
    with open(out_path, 'w', encoding='utf-8', newline='') as f:
        f.write(record)


def load_yaml_tests(files=None):
    dirname = os.path.dirname(__file__)
    paths = [
        os.path.join(dirname, name) for name in os.listdir(dirname)
        if name.startswith(os.path.splitext(os.path.basename(__file__))[0]) and
        os.path.splitext(name)[1] in {'.yml', '.yaml'} and
        os.path.isfile(os.path.join(dirname, name))]
    if files:
        paths += files
    for path in sorted(paths):
        tests = yaml.safe_load(open(path, encoding='utf-8').read())

        def make_test(test):
            if 'chat' in test['test'] and 'messages' in test['test']['chat']:
                for m in test['test']['chat']['messages']:
                    if 'append' in m:
                        val = subprocess.check_output(m['append'], shell=True, encoding='utf8')
                        if isinstance(val, bytes):
                            val = val.decode()
                        print(f'Appending {len(val)} characters')
                        m['content'] = m.get('content', '') + val
                        m.pop('append')

            def test_func(
                client: OpenAI, model_name: str, ollama_base_url: str, ollama_docker_url: str,
            ) -> TestResult:
                if 'chat' in test['test']:
                    return chat_test(client, model_name, test['test'])
                return bash_test(
                    client, model_name, ollama_base_url, ollama_docker_url, test['test'])
            try:
                register_test(test['name'], test['description'],
                              test.get('skip', False), test.get('version', 0),
                              test.get('category', None), test.get('requires', None))(test_func)
            except Exception:
                print(f'Failed to register {test["name"]}')
        for test in tests:
            make_test(test)


def sort_models(summary, output_dir, models):
    oldlist = None
    for summary_path in summary.split(','):
        try:
            out_path = (summary_path if os.path.dirname(summary_path) or
                        not os.path.isdir(output_dir) else os.path.join(output_dir, summary_path))
            if os.path.isfile(out_path):
                summ = open(out_path, encoding='utf-8').read()
                if '<tr><td>' in summ:
                    oldlist = [r.split('</td>', 1)[0] for r in summ.split('<tr><td>')[1:]]
                else:
                    oldlist = [r.split(' | ', 1)[0] for r in summ.split('\n| ')[2:]]
        except Exception:
            pass
        if oldlist:
            break
    if not oldlist:
        return models
    oldset = set(oldlist)
    newlist = [record[-1] for record in sorted([
        (-1 if m not in oldset else oldlist.index(m), idx, m)
        for idx, m in enumerate(models)])]
    return newlist


def main():  # noqa
    parser = argparse.ArgumentParser(
        description='Generate a model card for an Ollama model.',
        epilog='If there are files that starts with the same base name as '
        'this source file and ends with .yml or .yaml, they can contain a '
        'list of additional tests.\n'
        'All tests have "name", "description", "version" as an optional '
        'integer, "skip" as optional boolean or the string "hide", and '
        '"test".  A "skip" value of "hide" prevents the test from being '
        'selected and excludes its previous results from summaries, reports, '
        'and ranking calculations.  "test" must either '
        'have "chat" or "bash".\n"chat" contains "messages" and any other '
        'values to pass to the chat test.\n'
        '"bash" contains a list of bash commands or shell commands to execute '
        'in order.  The "test" also has optional "start" and "stop" command '
        'lists.  If a "start" command fails, the main "bash" commands are '
        'never run.  The "stop" commands are run regardless of success. '
        '"test" also has optional "timeout" in seconds per shell command, '
        '"env" a dictionary of environment variables, "cwd" and optional '
        'working directory.  The "env" values and the "bash" commands can '
        'contain the substring "{model}" which will be replaced with the '
        'current model name without any escaping.\n'
        ' The "test" key can also contain "present" and "absent" as optional '
        'lists of regex to match with the output of the chat or final main '
        'bash command.')
    parser.add_argument(
        'model', nargs='*',
        help='Exact model name (e.g. llama3.2:latest).  Use --models for '
        'filtering by regex.')
    parser.add_argument(
        '--models',
        help='If specified, run on all models that match this regex. Use an '
        'empty string to match all of them.')
    parser.add_argument(
        '--restart', help='Shell command to run between models')
    parser.add_argument(
        '--base-url', '--url',
        help='Ollama server base URL (default: http://localhost:11434)')
    parser.add_argument(
        '--docker-url',
        help='The url from inside of docker containers (default: '
        'http://host.docker.internal:11434).  If base-url is specified but '
        'this is not, this will be the same as base-url.')
    parser.add_argument(
        '-o', '--output', help='Output file path (default: stdout) or directory')
    parser.add_argument(
        '--yaml', '--yml', action='append', default=[],
        help='Additional yaml files with tests.')
    parser.add_argument(
        '-t', '--tests',
        help='Comma-separated list of test names to run.  Defaults to all '
        'tests not marked "skip".  Add "all" to include all tests, "default" '
        'to include the non-skip tests.  Tests marked skip: hide cannot be '
        'selected.')
    parser.add_argument(
        '-x', '--skip-tests',
        help='Comma-separated list of test names to skip')
    parser.add_argument(
        '--remove-tests',
        help='Comma-separated list of test names to remove')
    parser.add_argument(
        '-l', '--list-tests', action='store_true',
        help='List available tests and exit')
    parser.add_argument(
        '--metadata-only', action='store_true',
        help='Collect metadata only, skip all tests')
    parser.add_argument(
        '--timeout', type=float, default=300,
        help='Per-request timeout in seconds (default: %(default)s)')
    parser.add_argument(
        '-s', '--skip', action='store_true',
        help='Skip checking a model if the output file already exists.')
    parser.add_argument(
        '--raise', dest='raise_errors', action='store_true',
        help='Raise test errors for debugging')
    parser.add_argument(
        '-m', '--missing-tests', '--missing', action='store_true',
        help='Read an existing model card and run only missing tests plus '
        'first_load.')
    parser.add_argument(
        '-f', '--failed-tests', '--failed',
        # choices={'false', 'partial', 'full', 'passed'},
        default='false',
        help='Read an existing model card and run only failed tests plus '
        'first_load.  Using "full" will only rerun tests with no partial '
        'success.  Using "passed" will rerun only tests that passed.')
    parser.add_argument(
        '-r', '--require-first-load', action='store_true',
        help='If the first load fails, do not write a model card or proceed '
        'with other tests.')
    parser.add_argument(
        '--after', '--since',
        help='Any test older than this is considered missing.')
    parser.add_argument(
        '-n', '--dry-run', action='store_true',
        help='List what models and tests would be run, but do not run them.')
    parser.add_argument(
        '--summary',
        help='If specified, the name of a summary file to write.  If this '
        'does not include a directory, it will be written in the --output '
        'directory.  Use --collect to collect model cards in the output '
        'directory that were not processed in this run.  The summary is in '
        'markdown unless the name ends in .html.  Use a comma separated '
        'list for multiple summary files.')
    parser.add_argument(
        '--report',
        help='Generate a test report in markdown format.  If a '
        'comma-separated list, the first value is the output path and '
        'subsequent values are the tests to include.')
    parser.add_argument(
        '--collect', action='store_true',
        help='Collect older model cards for the summary and report.')
    parser.add_argument(
        '--hf', action='store_true',
        help='Use an OpenAI-compatible server that exposes model listings '
        'rather than Ollama.  Requires --base-url (for example %s).  A model '
        'must be named explicitly (for example '
        'deepseek-ai/DeepSeek-V4.1-Flash:cheapest); model enumeration is not '
        'used.  Ollama-only endpoints (/api/show, /api/ps, /api/tags) are '
        'replaced by Hugging Face hub queries where available.' % HF_BASE_URL)
    args = parser.parse_args()
    Config['hfmode'] = args.hf
    load_yaml_tests(args.yaml)
    if args.list_tests:
        for t in TEST_REGISTRY:
            if t.skip == 'always':
                continue
            tag = ' (hide)' if t.skip == 'hide' else ' (skip)' if t.skip else ''
            sys.stdout.write(f'{t.name:25s} {t.description}{tag}\n')
        sys.exit(0)
    if not args.dry_run:
        restart_command(args.restart)
    if Config['hfmode']:
        if not args.base_url:
            sys.stderr.write(
                'Error: --hf requires --base-url (for example '
                f'{HF_BASE_URL})\n')
            sys.exit(1)
        if args.models is not None or not args.model:
            sys.stderr.write(
                'Error: --hf requires an explicit model name; model '
                'enumeration is not supported\n')
            sys.exit(1)
        ollama_base_url = normalize_base_url(args.base_url)
    else:
        ollama_base_url = normalize_base_url(
            args.base_url or 'http://localhost:11434')
    ollama_docker_url = (
        args.docker_url or args.base_url or 'http://host.docker.internal:11434').rstrip('/')
    if args.remove_tests and not args.tests:
        args.tests = 'skip_all_tests'
    if Config['hfmode']:
        models = args.model
    elif not args.model or args.models is not None:
        models = list_models(ollama_base_url)
        if args.models:
            pattern = re.compile(args.models, re.IGNORECASE)
            models = [m for m in models if pattern.search(m)]
        if args.summary:
            models = sort_models(args.summary, args.output, models)
    else:
        models = args.model
    model_metadata = {}
    summary = {}
    for model in models:
        out_path = None
        if args.output:
            if args.output and os.path.isdir(args.output):
                out_path = os.path.join(args.output, f'{safe_filename(model)}.md')
            else:
                out_path = args.output
        if args.skip and out_path and os.path.exists(out_path):
            continue
        if not args.dry_run:
            sys.stderr.write(f'Fetching metadata for {model}\n')
        try:
            metadata = get_model_metadata_any(ollama_base_url, model)
        except requests.exceptions.ConnectionError:
            sys.stderr.write(
                f'Error: cannot connect to {ollama_base_url}\n',
            )
            sys.exit(1)
        except requests.exceptions.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                sys.stderr.write(f"Error: model '{model}' not found\n")
            else:
                sys.stderr.write(f'Error: {exc}\n')
            sys.exit(1)
        test_results: list[tuple[TestDefinition, TestResult]] = []
        if not args.metadata_only:
            ClientKwargs.update(dict(
                base_url=f'{ollama_base_url}/v1',
                api_key=os.environ.get('OPENAI_API_KEY', 'ollama'),
                timeout=args.timeout,
            ))
            client = OpenAI(**ClientKwargs)
            sel_tests = set(args.tests.split(',')) if args.tests else set()
            if 'all' in sel_tests:
                sel_tests = {
                    t.name for t in TEST_REGISTRY
                    if t.skip not in ('always', 'hide')}
            if 'default' in sel_tests or not args.tests:
                sel_tests |= {t.name for t in TEST_REGISTRY if not t.skip}
            if args.skip_tests:
                sel_tests -= set(args.skip_tests.split(','))
            # Tests marked skip: 'hide' can never be selected.
            sel_tests -= hidden_test_names()
            _, existing_results = load_existing_results(out_path)
            removed = False
            if args.remove_tests:
                for t in args.remove_tests.split(','):
                    if t in existing_results:
                        existing_results.pop(t, None)
                        removed = True
            if args.missing_tests:
                known = {t.name: t for t in TEST_REGISTRY}
                after = ''
                if args.after:
                    after = get_timestamp(args.after)
                sel_tests -= {name for name, r in existing_results.items()
                              if name not in known or
                              (r.version == known[name].version and (
                                  r.timestamp or '') >= after)}
            if args.failed_tests and str(args.failed_tests) != 'false':
                fparts = args.failed_tests.split(',')
                fmode = fparts[0]
                known = {t.name: t for t in TEST_REGISTRY}
                if fmode == 'passed':
                    sel_tests &= {name for name, r in existing_results.items()
                                  if name in known and result_passed(r)}
                elif fmode != 'full':
                    sel_tests &= {name for name, r in existing_results.items()
                                  if name in known and not result_passed(r)}
                else:
                    sel_tests &= {name for name, r in existing_results.items()
                                  if name in known and result_complete_fail(r)}
                if len(fparts) >= 2:
                    fbefore = get_timestamp(fparts[1])
                    sel_tests -= {name for name, r in existing_results.items()
                                  if r.timestamp and r.timestamp > fbefore}
            sel_tests.add('first_load')
            run_names = [t.name for t in TEST_REGISTRY if t.name in sel_tests]
            if len(run_names) <= 1:
                if removed:
                    run_names = []
                else:
                    model_metadata[metadata['name']] = metadata
                    continue
            if args.dry_run:
                sys.stderr.write(f'Fetching metadata for {model}\n')
                for name in run_names:
                    sys.stderr.write(f'  {name}\n')
                continue

            def save_func(out_path, metadata, existing_results):
                def save_progress(results):
                    if not out_path:
                        return
                    new_by_name = {test_def.name: result for test_def, result in results}
                    merged = [(test_def, new_by_name.get(
                        test_def.name, existing_results.get(test_def.name)))
                        for test_def in TEST_REGISTRY]
                    write_text_atomic(out_path, generate_report(
                        metadata, [r for r in merged if r[1] is not None]))
                return save_progress

            new_results = run_tests(
                client, model, ollama_base_url, ollama_docker_url, run_names,
                save_func(out_path, metadata, existing_results),
                args.raise_errors, args.require_first_load,
                prior_results=existing_results)
            if new_results is None:
                restart_command(args.restart)
                continue
            new_by_name = {test_def.name: result for test_def, result in new_results}
            test_results = [(test_def, new_by_name.get(
                test_def.name, existing_results.get(test_def.name)))
                for test_def in TEST_REGISTRY
            ]
            test_results = [r for r in test_results if r[1] is not None]
        report = generate_report(metadata, test_results)
        if args.output:
            write_text_atomic(out_path, report)
            sys.stderr.write(f'Report written to {out_path}\n')
        else:
            sys.stdout.write(report)
        add_to_summary(summary, model, metadata, {t.name: r for t, r in test_results})
        if not args.dry_run:
            restart_command(args.restart)
    if args.dry_run:
        return
    if (args.summary or args.report) and args.collect and os.path.isdir(args.output):
        for filename in os.listdir(args.output):
            path = os.path.join(args.output, filename)
            try:
                metadata, results = load_existing_results(path)
                metadata = model_metadata.pop(metadata['name'], metadata)
                if args.remove_tests and (set(results) & set(args.remove_tests.split(','))):
                    sys.stderr.write(f'Removing tests from {metadata["name"]}\n')
                    for t in args.remove_tests.split(','):
                        results.pop(t, None)
                    generate_report(metadata, results)
                add_to_summary(summary, metadata['name'], metadata, results)
            except Exception:
                pass
    if args.summary:
        for summ in args.summary.split(','):
            create_summary(summ, args.output, summary, models)
    if args.report:
        create_report(args.report, args.output, summary)


if __name__ == '__main__':
    main()
