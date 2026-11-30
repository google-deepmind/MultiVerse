# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Type-based infra classification that runs INSIDE the harness image.
# Python package owner: multiverse.tool_server.

This dependency-light module ships with the MultiVerse server package so the
harness image can classify assertion-side infrastructure errors without
importing the evaluator's dependencies.

It classifies by exception TYPE, walking only the explicit `__cause__` chain,
because that is what survives arbitrary message wording without confusing an
unrelated exception that Python attached as implicit `__context__`. A type
check recognizes `requests.exceptions.ReadTimeout` without importing
`requests` or depending on its error-message wording.

The design constraint that matters more than coverage: assertion code failing
because the model did not do its job must NEVER be called infra. Silently
routing genuine failures to "skipped" shrinks the denominator and inflates
scores, which is the same class of bug as scoring a timeout as a failure.
So logic errors are excluded up front and free-form message matching is never
classification evidence.
"""

import socket
import ssl

# Exception types that mean "the model's work was wrong", never "the
# infrastructure failed". Checked FIRST and never overridden: assertion code
# raising KeyError for a record the model never created is a model failure.
LOGIC_ERROR_TYPES = (
    AssertionError,
    KeyError,
    IndexError,
    AttributeError,
    NameError,
    TypeError,
    ValueError,
    ZeroDivisionError,
    StopIteration,
    NotImplementedError,
)

# Built-in/stdlib types that are unambiguously transport failures.
NETWORK_ERROR_TYPES = (
    TimeoutError,  # socket.timeout is an alias of this on py3.10+
    ConnectionError,
    ConnectionResetError,
    ConnectionAbortedError,
    ConnectionRefusedError,
    BrokenPipeError,
    socket.gaierror,
    socket.herror,
    ssl.SSLError,
)

# Modules whose exceptions are, by construction, about the network. Matching
# is (module, name) — never a bare name. The simulators define their own
# exception classes (APIs/*/SimulationEngine/custom_errors.py), and bare-name
# matching classified SeatsUnavailableError, MediaUnavailableError and a
# simulator's own ConnectionError as infrastructure. That silently removes
# genuine model failures from the denominator, which inflates every score —
# the same class of harm as scoring a timeout as a failure, in the opposite
# direction.
NETWORK_MODULE_PREFIXES = (
    "requests",
    "urllib3",
    "httpx",
    "httpcore",
    "http.client",
    "aiohttp",
    "socket",
    "ssl",
    "google.api_core",
    "google.auth",
    "google.genai",
    "openai",
    "anthropic",
    "litellm",
    "grpc",
)

# Name fragments that mark a transport failure, applied ONLY to exceptions
# whose module is in the allowlist above.
NETWORK_TYPE_NAME_PARTS = (
    "timeout",
    "connection",
    "connect",
    "sslerror",
    "protocolerror",
    "remotedisconnected",
    "incompleteread",
    "chunkedencodingerror",
    "resourceexhausted",
    "serviceunavailable",
    "unavailable",
    "toomanyrequests",
    "ratelimit",
    "deadlineexceeded",
    "internalservererror",
    "badgateway",
    "apierror",
)

# Request timeout, rate limiting, plus the WHOLE 5xx range. Enumerating
# selected server codes left 408, 501, 505, 508 and 529 (Anthropic's overload
# code) being read as definitive model failures. Any 5xx means the server
# could not serve the request, whatever the number.
REQUEST_TIMEOUT_STATUS = 408
RATE_LIMIT_STATUS = 429


def _is_infra_status(status: int) -> bool:
  return (
      status in (REQUEST_TIMEOUT_STATUS, RATE_LIMIT_STATUS)
      or 500 <= status <= 599
  )


_MAX_CHAIN = 10


def _chain(exc):
  """The exception and its explicit causes, innermost-last, bounded.

  Implicit ``__context__`` only means that another exception happened to be
  under handling when the current one was raised.  It is not evidence that
  the two failures share a cause and must not veto a decisive outer timeout.
  """
  seen = []
  current = exc
  while current is not None and len(seen) < _MAX_CHAIN:
    if any(current is item for item in seen):
      break
    seen.append(current)
    current = current.__cause__
  return seen


def _http_status(exc):
  """An HTTP status carried by this exception, if it exposes one."""
  for holder in (exc, getattr(exc, "response", None)):
    if holder is None:
      continue
    for attr in ("status_code", "status", "code"):
      value = getattr(holder, attr, None)
      try:
        status = int(value)
      except (TypeError, ValueError):
        continue
      if 100 <= status <= 599:
        return status
  return None


def http_status_from_exception(exc):
  """Return one numeric status from the bounded explicit cause chain."""
  if exc is None:
    return None
  for item in _chain(exc):
    status = _http_status(item)
    if status is not None:
      return status
  return None


def _is_network_type(exc) -> bool:
  """True when the exception's TYPE identifies a transport failure."""
  if isinstance(exc, NETWORK_ERROR_TYPES):
    return True
  module = (type(exc).__module__ or "").lower()
  if not module.startswith(NETWORK_MODULE_PREFIXES):
    return False
  name = type(exc).__name__.lower()
  return any(part in name for part in NETWORK_TYPE_NAME_PARTS)


def _is_provider_type(exc) -> bool:
  module = (type(exc).__module__ or "").lower()
  prefixes = (
      "openai",
      "anthropic",
      "litellm",
      "google.api_core",
      "google.auth",
      "google.genai",
      "google.generativeai",
      "google.cloud.aiplatform",
  )
  return any(
      module == prefix or module.startswith(prefix + ".") for prefix in prefixes
  )


def has_provider_exception(exc) -> bool:
  """Whether a trusted provider SDK type appears in the bounded cause chain.

  This deliberately makes no setup/transient decision. Callers can use it to
  keep an unclassified provider failure outside scoring after stronger
  structured classifiers decline it.
  """
  return exc is not None and any(
      _is_provider_type(item) for item in _chain(exc)
  )


def _is_typed_provider_auth_error(exc) -> bool:
  """True only for provider SDK types that identify credential failure.

  Matching SDK module + type keeps this narrower than generic auth phrases:
  an HTTPError includes its business URL in ``str(exc)``, and task data can
  legitimately contain words such as "credentials" or "authentication".
  """
  module = (type(exc).__module__ or "").lower()
  name = type(exc).__name__.lower()
  if (
      module == "openai" or module.startswith("openai.")
  ) and name == "authenticationerror":
    return True
  if module == "google.api_core.exceptions":
    # google-api-core exposes the HTTP-shaped Unauthorized/Forbidden classes
    # as well as gRPC-shaped Unauthenticated/PermissionDenied subclasses.
    # All four are typed provider credential/permission failures; checking
    # their exact module and class names avoids broad 401/403 message matching.
    return name in (
        "unauthenticated",
        "unauthorized",
        "forbidden",
        "permissiondenied",
    )
  if module == "google.auth.exceptions":
    return name in (
        "defaultcredentialserror",
        "refresherror",
        "transporterror",
    )
  return False


def classify_infra_exception(exc):
  """Short evidence string when `exc` is a transport failure, else None.

  A logic error anywhere in the chain wins: a timeout wrapped in a ValueError
  by assertion code is the assertion's problem, not the network's.
  """
  if exc is None:
    return None
  chain = _chain(exc)

  # 1. Any logic error in the chain means this is a model/authoring failure.
  for item in chain:
    if isinstance(item, LOGIC_ERROR_TYPES):
      return None

  # 2. HTTP status, when one is carried. Decisive in BOTH directions: a 408,
  #    429 or 5xx is infrastructure, and any other status is a request-level
  #    answer (a 404 for a record the model never created is a model
  #    failure), so it stops classification rather than falling through to
  #    the looser checks below.
  for item in chain:
    status = _http_status(item)
    if status is None:
      continue
    if _is_infra_status(status):
      return f"{type(item).__name__} HTTP {status}"
    # OpenAI's normal bad-key response is a typed AuthenticationError carrying
    # HTTP 401 and text such as "Incorrect API key provided". The deliberately
    # narrow phrase list below cannot safely include that generic text because
    # requests includes business URLs in HTTPError strings. Provider type +
    # status is the unambiguous signal, including when a wrapper and its cause
    # carry the two pieces separately.
    if status in (401, 403):
      for other in chain:
        if _is_typed_provider_auth_error(other):
          return f"{type(other).__name__} HTTP {status}"
    return None

  # 3. Type-based detection, scoped by module so a simulator's own exception
  #    class can never be mistaken for a network one.
  for item in chain:
    if _is_typed_provider_auth_error(item):
      return type(item).__name__
    if _is_network_type(item):
      return type(item).__name__

  # Message-only evidence is deliberately inadmissible. Assertion exceptions
  # can embed model-controlled DB values; treating provider-looking prose as
  # infrastructure lets a model remove its own sample from the denominator.
  return None
