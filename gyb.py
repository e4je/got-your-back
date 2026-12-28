#!/usr/bin/env python3
#
# Got Your Back
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""\n%s\n\nGot Your Back (GYB) is a command line tool which allows users to
backup and restore their Gmail.

For more information, see https://git.io/gyb/
"""

global __name__, __author__, __email__, __version__, __license__
__program_name__ = 'Got Your Back: Gmail Backup'
__author__ = 'Jay Lee'
__email__ = 'jay0lee@gmail.com'
__version__ = '1.97'
__license__ = 'Apache License 2.0 (https://www.apache.org/licenses/LICENSE-2.0)'
__website__ = 'git.io/gyb'
__db_schema_version__ = '6'
__db_schema_min_version__ = '6'        #Minimum for restore

global extra_args, options, allLabelIds, allLabels, gmail, reserved_labels, thread_msgid_map
extra_args = {'prettyPrint': False}
allLabelIds = dict()
allLabels = dict()
reserved_labels = ['inbox', 'spam', 'trash', 'unread', 'starred', 'important',
  'sent', 'draft', 'chat', 'chats', 'migrated', 'todo', 'todos', 'buzz',
  'bin', 'allmail', 'drafts', 'archive', 'archived', 'muted']
system_labels = ['INBOX', 'SPAM', 'TRASH', 'UNREAD', 'STARRED', 'IMPORTANT',
                 'SENT', 'DRAFT', 'CATEGORY_PERSONAL', 'CATEGORY_SOCIAL',
                 'CATEGORY_PROMOTIONS', 'CATEGORY_UPDATES', 'CATEGORY_FORUMS']
thread_msgid_map = {}
mbox_extensions = ['mbx', 'mbox', 'eml']

import argparse
import errno
from contextlib import ExitStack
from email.utils import parsedate_to_datetime
import tempfile
from csv import DictReader
import importlib
from io import BytesIO
import sys
import os
import os.path
from importlib.metadata import version as lib_version
import ipaddress
import multiprocessing
from urllib.parse import urlencode, urlparse, parse_qs
import wsgiref.simple_server
import wsgiref.util
import time
import calendar
import random
import struct
import platform
import datetime
import socket
import sqlite3
import ssl
import email
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import (format_datetime,
                         make_msgid)
import hashlib
import re
import string


def configure_utf8_stdio():
  """Force UTF-8 on std streams.

  The frozen GUI re-invokes this module's main() directly, bypassing the
  __main__ block, and windowed Windows builds otherwise inherit the cp936
  locale encoding while the GUI decodes the pipe as UTF-8 (mojibake).
  PYTHONIOENCODING alone proved unreliable in the frozen build.
  """
  for name in ('stdin', 'stdout', 'stderr'):
    stream = getattr(sys, name, None)
    reconfigure = getattr(stream, 'reconfigure', None)
    if reconfigure is not None:
      try:
        reconfigure(encoding='utf-8', errors='backslashreplace')
      except (ValueError, OSError):
        pass
from itertools import islice, chain
import base64
import json
import xml.etree.ElementTree as etree
from urllib.parse import urlencode
import configparser
import webbrowser
import threading

# Force use of our limited CA file
if getattr(sys, 'frozen', False):
  CA_CERTS_PEM = os.path.join(os.path.dirname(sys.executable), 'lib', 'cacerts.pem')
  if not os.path.isfile(CA_CERTS_PEM) and hasattr(sys, '_MEIPASS'):
    CA_CERTS_PEM = os.path.join(sys._MEIPASS, 'cacerts.pem')
  if not os.path.isfile(CA_CERTS_PEM):
    CA_CERTS_PEM = os.path.join(os.path.dirname(sys.executable), 'cacerts.pem')
else:
  CA_CERTS_PEM = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'cacerts.pem')
  if not os.path.isfile(CA_CERTS_PEM):
    CA_CERTS_PEM = 'cacerts.pem'
os.environ['REQUESTS_CA_BUNDLE'] = CA_CERTS_PEM
os.environ['DEFAULT_CA_BUNDLE_PATH'] = CA_CERTS_PEM
os.environ['HTTPLIB2_CA_CERTS'] = CA_CERTS_PEM
os.environ['SSL_CERT_FILE'] = CA_CERTS_PEM

import httplib2
import google.oauth2.service_account
import google_auth_oauthlib.flow
import google_auth_httplib2
import google.oauth2.id_token
import googleapiclient
from googleapiclient.discovery import build, build_from_document, V2_DISCOVERY_URI
from googleapiclient.http import MediaIoBaseUpload, BatchHttpRequest
import googleapiclient.errors

import fmbox
import gyb_history
from gyb_lock import directory_lock, export_lock
import gyb_remember as remember
import labellang

def getGYBVersion(divider="\n"):
  api_client_ver = lib_version('google-api-python-client')
  return ('Got Your Back %s~DIV~%s~DIV~%s - %s~DIV~Python %s.%s.%s %s-bit \
%s~DIV~google-api-client %s~DIV~%s %s' % (__version__, __website__, __author__, __email__,
sys.version_info[0], sys.version_info[1], sys.version_info[2],
struct.calcsize('P')*8, sys.version_info[3], api_client_ver, platform.platform(),
platform.machine())).replace('~DIV~', divider)

USER_AGENT = getGYBVersion(' | ')
# Override and wrap google_auth_httplib2 request methods so that the
# user-agent string is inserted into HTTP request headers.
def _request_with_user_agent(request_method):
  """Inserts the user-agent header kwargs sent to a method."""
  def wrapped_request_method(self, *args, **kwargs):
    if kwargs.get('headers') is not None:
      if kwargs['headers'].get('user-agent'):
        if USER_AGENT not in kwargs['headers']['user-agent']:
          # Save the existing user-agent header and tack on the user-agent.
          kwargs['headers']['user-agent'] = '%s %s' % (USER_AGENT, kwargs['headers']['user-agent'])
      else:
        kwargs['headers']['user-agent'] = USER_AGENT
    else:
      kwargs['headers'] = {'user-agent': USER_AGENT}
    return request_method(self, *args, **kwargs)
  return wrapped_request_method

google_auth_httplib2.Request.__call__ = _request_with_user_agent(
  google_auth_httplib2.Request.__call__)
google_auth_httplib2.AuthorizedHttp.request = _request_with_user_agent(
  google_auth_httplib2.AuthorizedHttp.request)

def SetupOptionParser(argv):
  tls_choices = ['TLSv1_2', 'TLSv1_3']
  tls_min_default = tls_choices[-1]
  parser = argparse.ArgumentParser(add_help=False)
  parser.add_argument('--email',
    dest='email',
    help='Full email address of user or group to act against')
  action_choices = ['backup','backup-chat', 'restore', 'restore-group', 'restore-mbox',
    'count', 'purge', 'purge-labels', 'print-labels', 'estimate', 'quota', 'reindex', 'revoke',
    'split-mbox', 'create-project', 'delete-projects', 'check-service-account', 'create-label',
    'authorize-operator']
  parser.add_argument('--action',
    choices=action_choices,
    dest='action',
    default='backup',
    help='Action to perform. Default is backup.')
  parser.add_argument('--search',
    dest='gmail_search',
    default='-is:chat',
    help='Optional: On backup, estimate, count and purge, Gmail search to \
scope operation against')
  parser.add_argument('--local-folder',
    dest='local_folder',
    help='Optional: On backup, restore, estimate, local folder to use. \
Default is GYB-GMail-Backup-<email>',
    default='XXXuse-email-addressXXX')
  parser.add_argument('--label-restored',
    action='append',
    dest='label_restored',
    help='Optional: On restore, all messages will additionally receive \
this label. For example, "--label_restored gyb-restored" will label all \
uploaded messages with a gyb-restored label.',
    default=[])
  parser.add_argument('--label-prefix',
                      action='append',
                      dest='label_prefix',
                      help='Optional: On restore, all labels will additionally receive \
  this prefix label. For example, "--label-prefix gyb-archive" will become main label of all \
  uploaded labels with a gyb-archive label. \
  ATTENTION - This is not compatible with --label-strip \
  ATTENTION - this will also create one INBOX and SENT specific label',
                      default=[])
  parser.add_argument('--strip-labels',
    dest='strip_labels',
    action='store_true',
    default=False,
    help='Optional: On restore and restore-mbox, strip existing labels from \
messages except for those explicitly declared with the --label-restored \
parameter.')
  parser.add_argument('--vault',
    action='store_true',
    default=None,
    dest='vault',
    help='Optional: On restore and restore-mbox, restored messages will not be\
visible in user\'s Gmail but are subject to Vault discovery/retention.')
  parser.add_argument('--service-account',
    action='store_true',
    dest='service_account',
    help='Google Workspace only. Use OAuth 2.0 Service \
Account to authenticate.')
  parser.add_argument('--use-admin',
    dest='use_admin',
    help='Optional: On restore-group, authenticate as this admin user.')
  parser.add_argument('--spam-trash',
    dest='spamtrash',
    action='store_true',
    help='Optional: Include Spam and Trash folders in backup, estimate and count actions. This is always enabled for purge.')
  parser.add_argument('--batch-size',
    dest='batch_size',
    metavar='{1 - 100}',
    type=int,
    choices=list(range(1,101)),
    default=0, # default of 0 means use per action default
    help='Optional: Sets the number of operations to perform at once.')
  parser.add_argument('--quota-profile',
    dest='quota_profile',
    choices=['new', 'legacy', 'custom'],
    default='new',
    help='Optional: Gmail API quota profile. "new" (default, projects '
         'created after 2026-05-01): 6000 quota units/user/minute, '
         'messages.get raw/full=60. "legacy": 15000 units/user/minute, '
         'messages.get=5. "custom": use --quota-units-per-minute with '
         'new-profile method costs.')
  parser.add_argument('--quota-units-per-minute',
    dest='quota_units_per_minute',
    type=int,
    default=0,
    help='Optional: With --quota-profile custom, per-user quota units '
         'per minute.')
  parser.add_argument('--quota-target-percent',
    dest='quota_target_percent',
    type=int,
    default=80,
    help='Initial quota utilization in percent (1-100, default 80).')
  parser.add_argument('--no-adaptive-quota',
    dest='adaptive_quota', action='store_false',
    help='Keep quota utilization fixed at --quota-target-percent. '
         'Backup and count otherwise adapt to Gmail rate limits.')
  parser.add_argument('--noresume', 
    action='store_true',
    help='Optional: On restores, start from beginning. Default is to resume \
where last restore left off.')
  parser.add_argument('--fast-incremental',
    dest='refresh',
    action='store_false',
    default=True,
    help='Optional: On backup, skips refreshing labels for existing message')
  parser.add_argument('--debug',
    action='store_true',
    dest='debug',
    help='Turn on verbose debugging and connection information \
(troubleshooting)')
  parser.add_argument('--memory-limit',
    dest='memory_limit',
    type=int,
    default=0,
    help='Limit in megabytes batch requests allow. Prevents memory issues.')
  if tls_choices:
    parser.add_argument('--tls-min-version',
      dest='tls_min_version',
      default=tls_min_default,
      choices=tls_choices,
      help='Set minimum version of TLS HTTPS connections require. Default is TLSv1_3')
    parser.add_argument('--tls-max-version',
      dest='tls_max_version',
      default=None,
      choices=tls_choices,
      help='Set maximum version of TLS HTTPS connections use. Default is no max')
  parser.add_argument('--ca-file',
    dest='ca_file',
    default=None,
    help='specify a certificate authority to use for validating HTTPS hosts.')
  parser.add_argument('--extra-reserved-labels',
    dest='extra_reserved_labels',
    nargs='+',
    help='extra labels that should be treated as reserved.')
  parser.add_argument('--extra-system-labels',
    dest='extra_system_labels',
    nargs='+',
    help='extra labels that should be treated as system labels.')
  parser.add_argument('--config-folder',
    dest='config_folder',
    help='Optional: Alternate folder to store config and credentials',
    default=getProgPath())
  parser.add_argument('--cleanup',
          action='store_true',
          dest='cleanup',
          help='Attempt to cleanup Message-Id, From and Date headers on restore to avoid issues. MAKES PERMANENT CHANGES TO RESTORED MESSAGES.')
  now_date_header = email.utils.formatdate(localtime=True)
  parser.add_argument('--cleanup-date',
          dest='cleanup_date',
          help=f'Date header to use if --cleanup is specified and IF message date header is missing or is not parsable. Format should look like "{now_date_header}". Defaults to now.',
          default=now_date_header)
  default_cleanup_from = 'GYB Restore <gyb-restore@gyb-restore.local>'
  parser.add_argument('--cleanup-from',
          dest='cleanup_from',
          help=f'From header to use if --cleanup is specified and IF message from header is missing or not parasable. Default is "{default_cleanup_from}". Use a similar format.',
          default=default_cleanup_from)
  parser.add_argument('--version',
    action='store_true',
    dest='version',
    help='print GYB version and quit')
  parser.add_argument('--short-version',
    action='store_true',
    dest='shortversion',
    help='Just print version and quit')
  parser.add_argument('--help',
    action='help',
    help='Display this message.')
  parser.add_argument('--keyless-project', action='store_true',
    help='Create a Gmail-only service account without downloading a key.')
  parser.add_argument('--impersonate-service-account', metavar='SERVICE_ACCOUNT_EMAIL',
    help='Use interactive Cloud login and IAM signJwt for read-only count or backup.')
  parser.add_argument('--organize-view', metavar='VIEW_ROOT', default=None,
    help='After a successful backup, sync a readable organized view '
         '(<VIEW_ROOT>/<email>/<label>/<date_subject_id>.eml) using hard '
         'links where possible. Original layout is untouched.')
  parser.add_argument('--require-remembered-login', action='store_true',
    help='Reuse stored credentials only. Never open a browser for this task.')
  parser.add_argument('--remember-operator-login', action='store_true',
    help='Reuse/store the operator login encrypted (Windows DPAPI) in the '
         'config folder for keyless access; off by default for the CLI.')
  args = parser.parse_args(argv)
  if not 1 <= args.quota_target_percent <= 100:
    parser.error('--quota-target-percent must be between 1 and 100')
  if args.quota_profile == 'custom' and args.quota_units_per_minute <= 0:
    parser.error('--quota-profile custom requires '
                 '--quota-units-per-minute greater than 0')
  if args.memory_limit < 0:
    parser.error('--memory-limit must be nonnegative')
  if args.action in ('backup', 'count'):
    profile = QUOTA_PROFILES[args.quota_profile]
    limit = (args.quota_units_per_minute if args.quota_profile == 'custom'
             else profile['units_per_minute'])
    cost = profile['costs']['gmail.users.messages.' +
                            ('get' if args.action == 'backup' else 'list')]
    if limit * args.quota_target_percent // 100 < cost:
      parser.error('Quota target too low for a single request (need %d units)' % cost)
  if args.keyless_project and args.action != 'create-project':
    parser.error('--keyless-project requires --action create-project')
  if args.action == 'authorize-operator' and not (
      args.impersonate_service_account and args.remember_operator_login
      and not args.require_remembered_login):
    parser.error('Operator login requires a service account and --remember-operator-login')
  if args.impersonate_service_account is not None:
    if args.action not in ('count', 'backup', 'authorize-operator') or args.use_admin:
      parser.error('Keyless access supports count and backup for --email only')
    if not re.fullmatch(r'[a-z0-9-]+@[a-z0-9.-]+\.iam\.gserviceaccount\.com',
                        args.impersonate_service_account):
      parser.error('Expected a service account email address')
    args.service_account = True
  if (args.keyless_project or args.impersonate_service_account) and args.debug:
    parser.error('HTTP debug logging is disabled for keyless access')
  return args

# Gmail API quota profiles.
# https://developers.google.com/gmail/api/reference/quota
# Projects created after 2026-05-01 ("new"): 6,000 quota units per user
# per minute (1,200,000 per project per minute); messages.list=5/page,
# messages.get full/raw=60, metadata/minimal=20, attachments.get=20,
# labels/profile=1.  Older projects ("legacy"): 15,000 units per user per
# minute and messages.get=5.  Whole-mailbox export cost is dominated by
# messages.get format=raw.
_NEW_QUOTA_COSTS = {
  "groupsmigration.archive.insert": 1,
  "gmail.users.labels.create": 5,
  "gmail.users.labels.delete": 5,
  "gmail.users.labels.list": 1,
  "gmail.users.messages.attachments.get": 20,
  "gmail.users.messages.batchDelete": 50,
  "gmail.users.messages.get": 60,
  "gmail.users.messages.get.metadata": 20,
  "gmail.users.messages.import": 25,
  "gmail.users.messages.insert": 25,
  "gmail.users.messages.list": 5,
  "gmail.users.history.list": 2,
  "gmail.users.getProfile": 1,
}
_LEGACY_QUOTA_COSTS = dict(
  _NEW_QUOTA_COSTS,
  **{"gmail.users.messages.get": 5,
     "gmail.users.messages.get.metadata": 5,
     "gmail.users.messages.attachments.get": 5})
QUOTA_PROFILES = {
  "new": {"units_per_minute": 6000, "costs": _NEW_QUOTA_COSTS},
  "legacy": {"units_per_minute": 15000, "costs": _LEGACY_QUOTA_COSTS},
  # custom uses new-profile method costs with a user-supplied limit
  "custom": {"units_per_minute": 6000, "costs": _NEW_QUOTA_COSTS},
}
# Backwards-compatible name: legacy costs were the historical table.
GOOGLEQUOTAS = _LEGACY_QUOTA_COSTS

# Structured status lines for the GUI (also readable on the CLI), e.g.
# GYB-STATUS {"type": "quota", "used_window": 4320, "limit": 6000, ...}
STATUS_PREFIX = "GYB-STATUS "
_backup_status = None


def emit_status(payload):
  if _backup_status:
    _backup_status(payload)
  try:
    print(STATUS_PREFIX + json.dumps(payload, ensure_ascii=False),
          flush=True)
  except Exception:
    pass


def quota_cost(method_id, request=None, profile="new"):
  """Quota units for one API method, or None if not quota-tracked."""
  costs = QUOTA_PROFILES.get(profile, QUOTA_PROFILES["new"])["costs"]
  if method_id == "gmail.users.messages.get" and request is not None:
    uri = getattr(request, "uri", "") or ""
    if "format=metadata" in uri or "format=minimal" in uri:
      return costs["gmail.users.messages.get.metadata"]
  return costs.get(method_id)


def quota_window_path(config_dir, mailbox):
  """Per-mailbox quota window file (one writer per mailbox, no clobbering
  between parallel batch workers sharing a config directory)."""
  key = hashlib.sha256((mailbox or '').strip().casefold().encode('utf-8'))
  return os.path.join(config_dir, 'quota-window', key.hexdigest() + '.json')


def _load_quota_window(path, wall_now, mailbox=None):
  """[(epoch, units)] from the last 60s; corrupt/missing degrades to []."""
  try:
    with open(path, encoding='utf-8') as handle:
      data = json.load(handle)
    if not isinstance(data, dict) or not isinstance(data.get('entries'), list):
      return []
    # Older files included an address. New files use just the hashed key.
    if mailbox and 'mailbox' in data and (
        not isinstance(data['mailbox'], str) or
        data['mailbox'].strip().casefold() != mailbox.strip().casefold()):
      return []
    entries = []
    for entry in data['entries']:
      if not isinstance(entry, list) or len(entry) != 2:
        continue
      ts, units = entry
      if (type(ts) in (int, float) and wall_now - 60.0 < ts <= wall_now + 5.0
          and type(units) is int and 0 < units <= sys.maxsize):
        entries.append((min(ts, wall_now), units))
    entries.sort(key=lambda entry: entry[0])
    return entries
  except (OSError, ValueError, RecursionError):
    return []


def _save_quota_window(path, entries):
  """Atomic replace; failures are silent (accounting must never break export)."""
  tmp = None
  try:
    folder = os.path.dirname(path) or '.'
    os.makedirs(folder, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=folder,
                                     delete=False) as handle:
      tmp = handle.name
      handle.write(json.dumps({'entries': entries}))
      handle.flush()
      os.fsync(handle.fileno())
    os.replace(tmp, path)
  except OSError:
    if tmp:
      try:
        os.unlink(tmp)
      except OSError:
        pass


class QuotaLimiter:
  """Sliding-window (60s) proactive limiter with usage statistics.

  acquire() blocks until the cost fits within target_percent of the
  per-minute limit, so we slow down before Google returns 403/429.
  clock/sleep/emit are injectable for tests.
  """

  def __init__(self, profile="new", units_per_minute=None,
               target_percent=80, clock=None, sleep=None, emit=None,
               adaptive=True, minimum_cost=None, persist_path=None,
               mailbox=None, wall_clock=None):
    if profile not in QUOTA_PROFILES:
      profile = "new"
    self.profile = profile
    self.limit = int(units_per_minute or
                     QUOTA_PROFILES[profile]["units_per_minute"])
    self.target_percent = max(1, min(100, int(target_percent)))
    self.target_limit = max(1, int(self.limit * self.target_percent / 100))
    self.adaptive = adaptive
    # Keep at least half the starting rate, and always fit one request.
    # The parser checks the initial target for both backup and count.
    if minimum_cost is None:
      minimum_cost = quota_cost("gmail.users.messages.get", profile=profile)
    self._floor = min(self.target_percent, max(
        self.target_percent // 2, (minimum_cost * 100 + self.limit - 1) // self.limit))
    self._success_since = None
    self._successes = 0
    self.clock = clock or time.monotonic
    self.sleep = sleep or time.sleep
    self.emit = emit if emit is not None else emit_status
    self._window = []          # [(timestamp, units), ...] last 60 seconds
    self.persist_path = persist_path
    self.wall_clock = wall_clock or time.time
    self._next_send = 0.0
    if persist_path:
      # Reload the unexpired tail of the previous process's window so the
      # GUI remaining-quota display (and pacing) is continuous across the
      # short-lived single-mailbox core processes.
      now = self.clock()
      wall_now = self.wall_clock()
      for ts, units in _load_quota_window(persist_path, wall_now, mailbox):
        self._window.append((now - (wall_now - ts), units))
      if self._window:
        last_ts, last_units = self._window[-1]
        # A lower target on restart cannot extend an expired charge.
        self._next_send = last_ts + min(60.0, last_units * 60.0 / self.target_limit)
    self.total_units = 0
    self.total_calls = 0
    self.waiting_seconds = 0.0
    self._last_emit = 0.0
    self.lock = threading.Lock()

  def _prune(self, now):
    cutoff = now - 60.0
    self._window = [(t, u) for t, u in self._window if t > cutoff]

  def _persist(self, now):
    if not self.persist_path:
      return
    # Record each charge before the HTTP request while the mailbox lock is
    # held. A killed worker skips atexit, and a late flush could overwrite
    # a replacement worker's newer window after the lock is released.
    wall_now = self.wall_clock()
    entries = [(wall_now - (now - ts), units) for ts, units in self._window]
    _save_quota_window(self.persist_path, entries)

  def used_window(self, now=None):
    now = self.clock() if now is None else now
    self._prune(now)
    return sum(u for _, u in self._window)

  def snapshot(self, state="ok", wait_seconds=0.0):
    used = self.used_window()
    remaining = max(0, self.limit - used)
    get_cost = quota_cost("gmail.users.messages.get", profile=self.profile) or 60
    return {
      "type": "quota", "state": state, "profile": self.profile,
      "used_window": used, "limit": self.limit,
      "target_limit": self.target_limit,
      "target_percent": self.target_percent,
      "adaptive": self.adaptive,
      "percent": round(used * 100.0 / self.limit, 1) if self.limit else 0,
      "remaining_units": remaining,
      "remaining_messages": remaining // get_cost,
      "cost_per_message": get_cost,
      "total_units": self.total_units, "total_calls": self.total_calls,
      "wait_seconds": round(float(wait_seconds), 1),
    }

  def _maybe_emit(self, state="ok", wait_seconds=0.0, force=False):
    now = self.clock()
    if force or now - self._last_emit >= 5.0:
      self._last_emit = now
      self.emit(self.snapshot(state, wait_seconds))

  def record_result(self, success, rate_limited=False):
    """One AIMD observation per HTTP exchange. Retry delays belong to _backoff."""
    if not self.adaptive:
      return
    with self.lock:
      if rate_limited:
        target = max(self._floor, self.target_percent * 3 // 4)
      elif success:
        now = self.clock()
        if self._success_since is None:
          self._success_since = now
        self._successes += 1
        # Require sustained success, even for very large batches.
        if self._successes < 3 or now - self._success_since < 60:
          return
        target = min(100, self.target_percent + 2)
      else:
        target = self.target_percent
      self._success_since = None
      self._successes = 0
      if target == self.target_percent:
        return
      self.target_percent = target
      self.target_limit = max(1, self.limit * target // 100)
    self._maybe_emit(force=True)

  def acquire(self, cost, calls=1):
    """Record cost, waiting proactively if it would exceed the target."""
    if cost <= 0:
      return 0.0
    if cost > self.target_limit:
      raise ValueError('Request costs %d units, above quota target %d. '
                       'Reduce --batch-size or increase the quota target.'
                       % (cost, self.target_limit))
    waited = 0.0
    while True:
      with self.lock:
        now = self.clock()
        used = self.used_window(now)
        if used + cost <= self.target_limit and now >= self._next_send:
          self._next_send = now + cost * 60.0 / self.target_limit
          self._window.append((now, cost))
          self.total_units += cost
          self.total_calls += calls
          self.waiting_seconds = 0.0
          self._persist(now)
          break
        # Seconds until enough of the window expires to fit this cost.
        excess = used + cost - self.target_limit
        freed = 0
        wait = max(0.0, self._next_send - now)
        for ts, units in self._window:
          if excess <= 0:
            break
          freed += units
          if freed >= excess:
            wait = max(wait, 0.05, ts + 60.0 - now)
            break
      # Wait outside the lock, emitting a countdown about once a second.
      self.waiting_seconds = wait
      if wait >= 1:
        self._maybe_emit("waiting", wait, force=True)
      step = min(1.0, wait)
      self.sleep(step)
      waited += step
      if wait > step:
        self._maybe_emit("waiting", wait - step)
    self._maybe_emit("ok", 0.0, force=waited >= 1)
    return waited


_quota_limiter = None


def get_quota_limiter():
  """Limiter configured from CLI options (created lazily, once)."""
  global _quota_limiter
  if _quota_limiter is None:
    opts = globals().get("options")
    profile = getattr(opts, "quota_profile", "new")
    units = getattr(opts, "quota_units_per_minute", 0)
    target = getattr(opts, "quota_target_percent", 80)
    action = getattr(opts, "action", None)
    # Only these actions hold the per-mailbox export_lock in main().
    exporting = action in ("backup", "count")
    mailbox = getattr(opts, "email", None)
    config_dir = getattr(opts, "config_folder", None)
    _quota_limiter = QuotaLimiter(
      profile=profile,
      units_per_minute=units if profile == "custom" and units else None,
      target_percent=target,
      adaptive=exporting and getattr(opts, "adaptive_quota", True),
      minimum_cost=quota_cost("gmail.users.messages.list", profile=profile)
                   if action == "count" else None,
      persist_path=(quota_window_path(config_dir, mailbox)
                    if exporting and config_dir and mailbox else None),
      mailbox=mailbox)
    # Show the reloaded window immediately instead of a fresh 6000.
    _quota_limiter._maybe_emit(force=True)
  return _quota_limiter


def _request_cost(request, profile):
  method_id = getattr(request, "methodId", None)
  if not method_id:
    return 0
  cost = quota_cost(method_id, request, profile)
  if cost is None:
    # Unknown Gmail method: charge the raw-get cost rather than exiting,
    # so new API methods degrade to slower instead of crashing.
    if method_id.startswith("gmail."):
      return quota_cost("gmail.users.messages.get", profile=profile) or 60
    return 0
  return cost


def getQuota(method):
  """Charge quota for a request/batch, waiting proactively if needed."""
  limiter = get_quota_limiter()
  if isinstance(method, BatchHttpRequest):
    requests = list(method._requests.values())
  else:
    requests = [method]
  total_cost = 0
  tracked_calls = 0
  for request in requests:
    cost = _request_cost(request, limiter.profile)
    if cost:
      total_cost += cost
      tracked_calls += 1
  if total_cost:
    if total_cost > limiter.target_limit:
      systemErrorExit(2, '本次请求需要 %d 单位，超过当前配额目标 %d 单位。'
                      '请减小 --batch-size 或调高配额目标。'
                      % (total_cost, limiter.target_limit))
    limiter.acquire(total_cost, calls=tracked_calls)
  return total_cost


# Kept for backwards compatibility with the old token-bucket API.
class QuotaBucket(QuotaLimiter):
  def __init__(self, size, interval, refill_size):
    units = int(refill_size * 60 / interval) if interval else size
    super().__init__(profile="legacy", units_per_minute=units,
                     target_percent=100)

  def get(self, method):
    cost = quota_cost(method, profile="legacy")
    if cost is None:
      systemErrorExit(1, "missing quota data for method: " + method)
    self.acquire(cost)


buckets = {
    "gmail": None,  # replaced by get_quota_limiter()
    "groupsmigration": None,
}

def getProgPath():
  if os.environ.get('STATICX_PROG_PATH', False):
    # StaticX static executable
    return os.path.dirname(os.environ['STATICX_PROG_PATH'])
  elif getattr(sys, 'frozen', False):
    # PyInstaller exe
    return os.path.dirname(sys.executable)
  else:
    # Source code
    return os.path.dirname(os.path.realpath(__file__))

GMAIL_FORBIDDEN = 'Gmail 拒绝访问，请检查邮箱状态和只读委派范围'


_OAUTH_REFRESH_REASONS = (
  ('invalid_scope', '登录授权范围与当前版本不匹配，请重新授权'),
  ('invalid_client', 'OAuth 客户端被拒绝，请重新授权'),
  ('invalid_rapt', 'Google 要求重新验证身份，请重新授权'),
  ('rapt_required', 'Google 要求重新验证身份，请重新授权'),
  ('reauthentication is needed', 'Google 要求重新验证身份，请重新授权'),
  ('temporarily_unavailable', 'Google 登录服务暂时不可用'),
  ('invalid_grant', '登录已失效，请重新授权'),
)


def oauth_refresh_reason(exc):
  """Safe category when Google answered with an OAuth error.

  A RefreshError means the request reached Google and was rejected;
  reporting it as a network/proxy failure sends the user to the wrong
  layer.  Only allowlisted error names are matched, never raw text.
  """
  if not isinstance(exc, google.auth.exceptions.RefreshError):
    return ''
  text = str(exc).lower()
  for needle, reason in _OAUTH_REFRESH_REASONS:
    if needle in text:
      return reason
  if getattr(exc, 'retryable', False):
    return 'Google 登录服务暂时不可用'
  return 'Google 拒绝刷新登录，请重新授权'


def transport_failure_reason(exc):
  """Safe Chinese category for a transport failure; never exception text.

  Distinguishes the layers a user can act on: proxy port, CONNECT
  rejection, timeout, TLS/certificate, missing local CA bundle.
  """
  oauth_reason = oauth_refresh_reason(exc)
  if oauth_reason:
    return oauth_reason
  try:
    from gyb_gui_logic import _proxy_failure_reason
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
      seen.add(id(current))
      reason = _proxy_failure_reason(current)
      if reason != '连接失败':
        return reason
      current = current.__cause__ or current.__context__
    return '网络连接失败'
  except Exception:
    return '网络连接失败'


def oauth_login_invalid(exc):
  """True only for a definite OAuth invalid-grant response.

  A proxy/TLS/timeout error whose text merely contains 'invalid_grant'
  must never clear the saved login or mark it expired.
  """
  if not isinstance(exc, google.auth.exceptions.RefreshError):
    return False
  if getattr(exc, 'retryable', False):
    return False
  text = str(exc).lower()
  if 'invalid_rapt' in text or 'rapt_required' in text:
    return False
  return 'invalid_grant' in text or login_expired(exc)


def login_expired(exc):
  # Only structured OAuth/IAM expiry signals count.  A bare "401" in an
  # HTML error page or proxy response must not clear the saved login.
  text = str(exc).lower()
  if 'invalid_rapt' in text or 'rapt_required' in text:
    return False
  return isinstance(exc, google.auth.exceptions.RefreshError) and any(
    s in text for s in ('unauthenticated', 'expired or revoked',
                        'invalid_token', 'invalid_grant'))


def gmail_auth_error(exc, *, keyless=False, service_account=False):
  """Safe, shared single-mailbox and batch diagnostics. Never relay OAuth data."""
  text = str(exc).lower()
  if 'invalid_grant' in text and (keyless or service_account) and any(s in text for s in (
      'email', 'user', 'account', 'suspended', 'disabled', 'deleted')):
    return 'mailbox_unavailable', '邮箱无法模拟，请检查用户是否存在、是否已停用或尚未开通 Gmail'
  if login_expired(exc):
    return 'token_expired', '登录授权已失效，请重新登录后继续导出'
  if 'unauthorized_client' in text or 'client is unauthorized to retrieve access tokens' in text:
    scope = ('https://www.googleapis.com/auth/gmail.readonly' if keyless
             else 'https://mail.google.com/')
    return 'dwd_not_authorized', '请超级管理员以服务账号唯一 ID 为客户端 ID 添加域名级委派范围 ' + scope
  if 'signjwt' in text or (keyless and 'permission_denied' in text
                           and not isinstance(exc, googleapiclient.errors.HttpError)):
    return ('signjwt_missing', '请管理员在 Google Cloud IAM 中为操作者授予目标服务账号的 '
            'iam.serviceAccounts.signJwt 权限，并检查是否已启用 IAM Service Account Credentials API')
  if isinstance(exc, googleapiclient.errors.HttpError):
    if keyless:
      return 'gmail_forbidden', GMAIL_FORBIDDEN
    if service_account:
      return 'gmail_forbidden', 'Gmail 拒绝访问，请检查邮箱状态和域名级委派范围'
    return 'insufficient_scope', 'Gmail 拒绝访问，请检查邮箱状态并重新授权读取邮件'
  if 'invalid_grant' in text and (keyless or service_account) and any(s in text for s in (
      'email', 'user', 'account', 'suspended', 'disabled', 'deleted')):
    return 'mailbox_unavailable', '邮箱无法模拟，请检查用户是否存在、是否已停用或尚未开通 Gmail'
  if service_account and not keyless:
    return 'dwd_not_authorized', '请检查服务账号密钥、域名级委派的客户端 ID 和范围 https://mail.google.com/'
  if keyless and 'invalid_grant' not in text:
    return 'delegation_failed', '服务账号委派失败，请检查邮箱权限或稍后重试'
  return 'token_expired', '登录授权已失效，请重新登录后继续导出'


def _export_auth_message(exc):
  opts = globals().get('options')
  kind, hint = gmail_auth_error(
      exc, keyless=bool(getattr(opts, 'impersonate_service_account', None)),
      service_account=getattr(opts, 'service_account', False))
  return '授权错误 [%s] %s。' % (kind, hint)


def _exit_export_auth_error(exc, code):
  if getattr(globals().get('options'), 'action', None) in ('backup', 'count'):
    message = _export_auth_message(exc)
    if getattr(options, 'require_remembered_login', False) and '[token_expired]' in message:
      code = 23
    print(message, file=sys.stderr)
    sys.exit(code)


def getValidOauth2TxtCredentials(force_refresh=False):
  """Gets OAuth2 credentials which are guaranteed to be fresh and valid."""
  credentials = getOauth2TxtStorageCredentials()
  if (credentials and credentials.expired) or force_refresh:
    retries = 3
    for n in range(1, retries+1):
      try:
        req = google_auth_httplib2.Request(_createHttpObj())
        credentials.refresh(req)
      except google.auth.exceptions.RefreshError as e:
        if getattr(e, 'retryable', False):
          # Temporary OAuth service failure, not an expired login.
          if os.getenv('GYB_GUI'):
            raise LoginRefreshError('登录服务暂时不可用') from None
          if n != retries:
            waitOnFailure(n, retries, 'retryable refresh error')
            continue
          systemErrorExit(4, '暂时无法刷新登录，请稍后重试。')
        _exit_export_auth_error(e, 18)
        systemErrorExit(18, str(e))
      except (google.auth.exceptions.TransportError, OSError, RuntimeError) as e:
        # Network-stage failures only; writeCredentials below is kept
        # out of this handler so disk errors are not misread as network.
        if os.getenv('GYB_GUI'):
          raise LoginRefreshError(transport_failure_reason(e)) from None
        if n != retries:
          waitOnFailure(n, retries, transport_failure_reason(e))
          continue
        systemErrorExit(4, '网络连接失败（%s）。' % transport_failure_reason(e))
      writeCredentials(credentials)
      break
  elif credentials is None or not credentials.valid:
    if getattr(options, 'require_remembered_login', False):
      raise LoginRequiredError('[login_required] 请先在「账号与授权」页登录个人账号。')
    requestOAuthAccess()
    credentials = getOauth2TxtStorageCredentials()
  return credentials

def getOauth2TxtStorageCredentials():
  auth_as = options.use_admin if options.use_admin else options.email
  cfgFile = os.path.join(options.config_folder, '%s.cfg' % auth_as)
  oauth_string = readFile(cfgFile, continueOnError=True, displayError=False)
  if not oauth_string:
    return
  oauth_data = json.loads(oauth_string)
  if 'dpapi' in oauth_data:
    try:
      oauth_data = remember.read_personal(oauth_data)
    except Exception:
      raise LoginRequiredError('[login_required] 无法读取本机授权，请重新授权。') from None
    # CLI refreshes of a desktop credential must also stay encrypted.
    options.protected_personal = True
  oauth_data['type'] = 'authorized_user'
  if os.environ.get('GOOGLE_API_CLIENT_CERTIFICATE') and \
     os.environ.get('GOOGLE_API_CLIENT_PRIVATE_KEY'):
      oauth_data['token_uri'] = 'https://oauth2.mtls.googleapis.com/token'
  else:
      oauth_data['token_uri'] = 'https://oauth2.googleapis.com/token'
  google.oauth2.credentials._GOOGLE_OAUTH2_TOKEN_ENDPOINT = oauth_data['token_uri']
  creds = google.oauth2.credentials.Credentials.from_authorized_user_info(oauth_data)
  creds.token = oauth_data.get('token', oauth_data.get('auth_token', ''))
  creds._id_token = oauth_data.get('id_token_jwt', oauth_data.get('id_token', None))
  token_expiry = oauth_data.get('token_expiry', '1970-01-01T00:00:01Z')
  creds.expiry = datetime.datetime.strptime(token_expiry, '%Y-%m-%dT%H:%M:%SZ')
  return creds

def getOAuthClientIDAndSecret():
  """Retrieves the OAuth client ID and client secret from JSON."""
  MISSING_CLIENT_SECRETS_MESSAGE = """Please configure a project

To make GYB run you will need to populate the client_secrets.json file. Try
running:

%s --action create-project --email %s

""" % (sys.argv[0], options.email)
  filename = os.path.join(options.config_folder, 'client_secrets.json')
  cs_data = readFile(filename, continueOnError=True, displayError=True)
  if not cs_data:
    systemErrorExit(14, MISSING_CLIENT_SECRETS_MESSAGE)
  try:
    cs_json = json.loads(cs_data)
    client_id = cs_json['installed']['client_id']
    # chop off .apps.googleusercontent.com suffix as it's not needed
    # and we need to keep things short for the Auth URL.
    client_id = re.sub(r'\.apps\.googleusercontent\.com$', '', client_id)
    client_secret = cs_json['installed']['client_secret']
  except (ValueError, IndexError, KeyError):
    systemErrorExit(3, 'the format of your client secrets file:\n\n%s\n\n'
                    'is incorrect. Please recreate the file.' % filename)
  return (client_id, client_secret)

def requestOAuthAccess():
  if os.getenv('GYB_GUI') and not remember.supported():
    raise LoginStorageError
  auth_as = options.use_admin if options.use_admin else options.email
  credentials = getOauth2TxtStorageCredentials()
  if credentials and credentials.valid:
    return
  client_id, client_secret = getOAuthClientIDAndSecret()
  possible_scopes = ['https://www.googleapis.com/auth/gmail.modify', # Gmail modify
                     'https://www.googleapis.com/auth/gmail.readonly', # Gmail readonly
                     'https://www.googleapis.com/auth/gmail.insert https://www.googleapis.com/auth/gmail.labels', # insert and labels
                     'https://mail.google.com/', # Gmail Full Access
                     '', # No Gmail
                     'https://www.googleapis.com/auth/apps.groups.migration', # Groups Archive Restore
                     'https://www.googleapis.com/auth/drive.appdata'] # Drive app config (used for quota)
  selected_scopes = [' ', ' ', ' ', '*', ' ', '*', '*']
  menu = '''Select the actions you wish GYB to be able to perform for %s

[%s]  0)  Gmail Backup And Restore - read/write mailbox access
[%s]  1)  Gmail Backup Only - read-only mailbox access
[%s]  2)  Gmail Restore Only - write-only mailbox access and label management
[%s]  3)  Gmail Full Access - read/write mailbox access and message purge
[%s]  4)  No Gmail Access

[%s]  5)  Groups Restore - write to Google Workspace Groups Archive
[%s]  6)  Storage Quota - Drive app config scope used for --action quota

      7)  Continue
'''
  os.system(['clear', 'cls'][os.name == 'nt'])
  while True:
    selection = input(menu % tuple([auth_as]+selected_scopes))
    try:
      if int(selection) > -1 and int(selection) <= 6:
        if selected_scopes[int(selection)] == ' ':
          selected_scopes[int(selection)] = '*'
          if int(selection) > -1 and int(selection) <= 4:
            for i in range(0,5):
              if i == int(selection):
                continue
              selected_scopes[i] = ' '
        else:
          selected_scopes[int(selection)] = ' '
      elif selection == '7':
        at_least_one = False
        for i in range(0, len(selected_scopes)):
          if selected_scopes[i] in ['*',]:
            if i == 4:
              continue
            at_least_one = True
        if at_least_one:
          break
        else:
          os.system(['clear', 'cls'][os.name == 'nt'])
          print("YOU MUST SELECT AT LEAST ONE SCOPE!\n")
          continue
      else:
        os.system(['clear', 'cls'][os.name == 'nt'])
        print('NOT A VALID SELECTION!\n')
        continue
      os.system(['clear', 'cls'][os.name == 'nt'])
    except ValueError:
      os.system(['clear', 'cls'][os.name == 'nt'])
      print('NOT A VALID SELECTION!\n')
      continue
  scopes = ['email',]
  for i in range(0, len(selected_scopes)):
    if selected_scopes[i] == '*':
      scopes.append(possible_scopes[i])
  credentials = _run_oauth_flow(client_id, client_secret, scopes, access_type='offline',
                                login_hint=auth_as, local_server=bool(os.getenv('GYB_GUI')))
  writeCredentials(credentials)

def writeCredentials(creds):
  auth_as = options.use_admin if options.use_admin else options.email
  cfgFile = os.path.join(options.config_folder, '%s.cfg' % auth_as)
  creds_data = {
    'token': creds.token,
    'refresh_token': creds.refresh_token,
    'token_uri': creds.token_uri,
    'client_id': creds.client_id,
    'client_secret': creds.client_secret,
    'id_token': creds.id_token,
    'token_expiry': creds.expiry.strftime('%Y-%m-%dT%H:%M:%SZ'),
    }
  expected_iss = ['https://accounts.google.com', 'accounts.google.com']
  if _getValueFromOAuth('iss', creds) not in expected_iss:
    systemErrorExit(13, 'Wrong OAuth 2.0 credentials issuer. Got %s, expected one of %s' % (_getValueFromOAuth('iss', creds), ', '.join(expected_iss)))
  creds_data['decoded_id_token'] = _decodeIdToken(creds)
  if os.getenv('GYB_GUI') or getattr(options, 'protected_personal', False):
    if not remember.save_personal(cfgFile, creds_data):
      raise LoginStorageError
    return
  data = json.dumps(creds_data, indent=2, sort_keys=True)
  writeFile(cfgFile, data)

def _decodeIdToken(credentials=None):
  credentials = credentials if credentials is not None else getValidOauth2TxtCredentials()
  httpc = google_auth_httplib2.Request(_createHttpObj())
  return google.oauth2.id_token.verify_oauth2_token(
    credentials.id_token,
    httpc,
    clock_skew_in_seconds=10)

def _getValueFromOAuth(field, credentials=None):
  id_token = _decodeIdToken(credentials)
  return id_token.get(field, 'Unknown')

#
# Read a file
#
def readFile(filename, mode='r', continueOnError=False, displayError=True, encoding=None):
  try:
    if filename != '-':
      if not encoding:
        with open(os.path.expanduser(filename), mode) as f:
          return f.read()
      with codecs.open(os.path.expanduser(filename), mode, encoding) as f:
        content = f.read()
# codecs does not strip UTF-8 BOM (ef:bb:bf) so we must
        if not content.startswith(codecs.BOM_UTF8):
          return content
        return content[3:]
    return unicode(sys.stdin.read())
  except IOError as e:
    if continueOnError:
      if displayError:
        sys.stderr.write(str(e))
      return None
    systemErrorExit(6, e)
  except (LookupError, UnicodeDecodeError, UnicodeError) as e:
    systemErrorExit(2, str(e))

def doGYBCheckForUpdates(forceCheck=False, debug=False):

  def _LatestVersionNotAvailable():
    if forceCheck:
      systemErrorExit(4, 'GYB Latest Version information not available')
  last_update_check_file = os.path.join(options.config_folder, 'lastcheck.txt')
  current_version = __version__
  now_time = calendar.timegm(time.gmtime())
  check_url = 'https://api.github.com/repos/jay0lee/got-your-back/releases' # includes pre-releases
  if not forceCheck:
    last_check_time_str = readFile(last_update_check_file, continueOnError=True, displayError=False)
    last_check_time = int(last_check_time_str) if last_check_time_str and last_check_time_str.isdigit() else 0
    if last_check_time > now_time-604800:
      return
    check_url = check_url + '/latest' # latest full release
  headers = {'Accept': 'application/vnd.github.v3.text+json',
             'User-Agent': getGYBVersion(' | ')}
  anonhttpc = _createHttpObj()
  try:
    (_, c) = anonhttpc.request(check_url, 'GET', headers=headers)
    try:
      release_data = json.loads(c.decode('utf-8'))
    except ValueError:
      _LatestVersionNotAvailable()
      return
    if isinstance(release_data, list):
      release_data = release_data[0] # only care about latest release
    if not isinstance(release_data, dict) or 'tag_name' not in release_data:
      _LatestVersionNotAvailable()
      return
    latest_version = release_data['tag_name']
    if latest_version[0].lower() == 'v':
      latest_version = latest_version[1:]
    if forceCheck or (latest_version > current_version):
      print('Version Check:\n Current: {0}\n Latest: {1}'.format(current_version, latest_version))
    if latest_version <= current_version:
      writeFile(last_update_check_file, str(now_time), continueOnError=True, displayError=forceCheck)
      return
    announcement = release_data.get('body_text', 'No details about this release')
    sys.stderr.write('\nGYB %s release notes:\n\n' % latest_version)
    sys.stderr.write(announcement)
    try:
      print('\n\nHit CTRL+C to visit the GYB website and download the latest release or wait 15 seconds to continue with this boring old version. GYB won\'t bother you with this announcement for 1 week or you can create a file named noupdatecheck.txt in the same location as gyb.py or gyb.exe and GYB won\'t ever check for updates.')
      time.sleep(15)
    except KeyboardInterrupt:
      webbrowser.open(release_data['html_url'])
      print('GYB exiting for update...')
      sys.exit(0)
    writeFile(last_update_check_file, str(now_time), continueOnError=True, displayError=forceCheck)
    return
  except (httplib2.HttpLib2Error, httplib2.ServerNotFoundError):
    return

def getAPIVer(api):
  if api == 'oauth2':
    return 'v2'
  elif api == 'gmail':
    return 'v1'
  elif api == 'groupsmigration':
    return 'v1'
  elif api == 'drive':
    return 'v2'
  return 'v1'

def getAPIScope(api):
  if api == 'gmail':
    return ['https://mail.google.com/']
  elif api == 'groupsmigration':
    return ['https://www.googleapis.com/auth/apps.groups.migration']
  elif api == 'drive':
    return ['https://www.googleapis.com/auth/drive.appdata']

def get_cert_files():
    return (os.environ.get('GOOGLE_API_CLIENT_CERTIFICATE'),
            os.environ.get('GOOGLE_API_CLIENT_PRIVATE_KEY'),
            None)

def getClientOptions():
    client_options = {}
    if os.environ.get('GOOGLE_API_CLIENT_CERTIFICATE') and \
       os.environ.get('GOOGLE_API_CLIENT_PRIVATE_KEY'):
        client_options['client_encrypted_cert_source'] = get_cert_files
    return client_options

def buildGAPIObject(api, httpc=None):
  if not httpc:
    credentials = getValidOauth2TxtCredentials()
    httpc = google_auth_httplib2.AuthorizedHttp(credentials, _createHttpObj())
  if options.debug:
    extra_args['prettyPrint'] = True
  if os.path.isfile(os.path.join(options.config_folder, 'extra-args.txt')):
    config = configparser.ConfigParser()
    config.optionxform = str
    config.read(os.path.join(options.config_folder, 'extra-args.txt'))
    extra_args.update(dict(config.items('extra-args')))
  version = getAPIVer(api)
  client_options = getClientOptions()
  if api in ['drive', 'oauth2']:
    discoveryServiceUrl = None
  else:
    discoveryServiceUrl = V2_DISCOVERY_URI
  try:
    service = build(
            api,
            version,
            http=httpc,
            cache_discovery=False,
            client_options=client_options,
            discoveryServiceUrl=discoveryServiceUrl,
            static_discovery=False,
            num_retries=10)
  except googleapiclient.errors.UnknownApiNameOrVersion:
    disc_file = os.path.join(options.config_folder, f'{api}-{version}.json')
    if os.path.isfile(disc_file):
      with open(disc_file, 'r') as f:
        discovery = f.read()
      service = build_from_document(discovery,
        http=httpc)
    else:
      print('No online discovery doc and %s does not exist locally'
        % disc_file)
      raise
  if os.environ.get('GOOGLE_API_CLIENT_CERTIFICATE') and \
       os.environ.get('GOOGLE_API_CLIENT_PRIVATE_KEY'):
           root_url = service._rootDesc.get('rootUrl')
           mtls_root_url = service._rootDesc.get('mtlsRootUrl')
           if not mtls_root_url:
               if api == 'oauth2':
                   # OA2 API is broken on mTLS, just use regular host
                   mtls_root_url = root_url
               else:
                   mtls_root_url = re.sub(r'googleapis\.com',
                                          'mtls.googleapis.com',
                                          root_url)
           base_url = service._rootDesc.get('baseUrl')
           base_url_suffix = base_url.replace(root_url, '')
           mtls_base_url = f'{mtls_root_url}{base_url_suffix}'

           # force TLS URLs
           service._rootDesc['baseUrl'] = mtls_base_url
           service._rootDesc['rootUrl'] = mtls_root_url
           service._baseUrl = mtls_base_url
           # rebuild functions like batch with TLS URL
           service._add_basic_methods(
                   service._resourceDesc,
                   service._rootDesc,
                   service._schema)
  return service

def buildGAPIServiceObject(api, soft_errors=False):
  global extra_args
  auth_as = options.use_admin if options.use_admin else options.email
  if options.impersonate_service_account:
    from google.auth import impersonated_credentials
    if api != 'gmail':
      sys.exit('Keyless access requires Gmail')
    credentials = impersonated_credentials.Credentials(
        source_credentials=getCloudCredentials(
            None, renewable=True,
            remember_dir=(options.config_folder
                          if getattr(options, 'remember_operator_login', False)
                          else None),
            service_account=options.impersonate_service_account,
            require_remembered=getattr(
                options, 'require_remembered_login', False)),
        target_principal=options.impersonate_service_account,
        target_scopes=['https://www.googleapis.com/auth/gmail.readonly'],
        subject=auth_as)
  else:
    scopes = getAPIScope(api)
    credentials = getSvcAcctCredentials(scopes, auth_as)
  if options.debug:
    extra_args['prettyPrint'] = True
  if os.path.isfile(os.path.join(options.config_folder, 'extra-args.txt')):
    config = configparser.ConfigParser()
    config.optionxform = str
    ex_args_file = os.path.join(options.config_folder, 'extra-args.txt')
    config.read(ex_args_file)
    extra_args.update(dict(config.items('extra-args')))
  httpc = _createHttpObj()
  request = google_auth_httplib2.Request(httpc)
  credentials.refresh(request)
  version = getAPIVer(api)
  client_options = getClientOptions()
  if api in ['drive', 'oauth2']:
    discoveryServiceUrl = None
  else:
    discoveryServiceUrl = V2_DISCOVERY_URI
  try:
    service = build(
            api,
            version,
            http=httpc,
            cache_discovery=False,
            client_options=client_options,
            discoveryServiceUrl=discoveryServiceUrl,
            static_discovery=False,
            num_retries=10)
    service._http = google_auth_httplib2.AuthorizedHttp(credentials, http=httpc)
    return service
  except (httplib2.ServerNotFoundError, RuntimeError) as e:
    systemErrorExit(4, type(e).__name__)
  except google.auth.exceptions.RefreshError as e:
    _exit_export_auth_error(e, 5)
    if isinstance(e.args, tuple):
      e = e.args[0]
    systemErrorExit(5, e)

RETRYABLE_REASONS = {
    'rateLimitExceeded', 'userRateLimitExceeded', 'backendError',
    'quotaExceeded', 'RESOURCE_EXHAUSTED', 'internalError',
}
DAILY_LIMIT_REASONS = {'dailyLimitExceeded', 'daily_limit_exceeded'}
# Total time one API call may spend backing off before giving up; the
# export state is preserved either way and a rerun resumes incrementally.
MAX_RETRY_WAIT_SECONDS = 900


def retry_decision(http_status, reason, retry_reasons=()):
  """Classify an HttpError: 'retry', 'daily_limit' or 'fatal'."""
  reason = str(reason)
  if reason in DAILY_LIMIT_REASONS or 'dailyLimitExceeded' in reason:
    return 'daily_limit'
  if http_status == 429 or http_status >= 500:
    return 'retry'
  if (reason in RETRYABLE_REASONS or reason in retry_reasons
      or http_status in retry_reasons):
    return 'retry'
  # Google sometimes reports per-minute quota as 403 + quota wording.
  if http_status == 403 and 'quota' in reason.lower():
    return 'retry'
  return 'fatal'


def backoff_seconds(n, rand=None):
  """Exponential backoff with jitter, capped at 60s per wait."""
  rand = rand or (lambda: random.randint(1, 1000) / 1000.0)
  return min(60.0, float(2 ** n)) + rand()


def retry_after(error):
  value = getattr(error, 'resp', {}).get('retry-after')
  if not value:
    return 0
  try:
    return max(0, int(value))
  except (ValueError, TypeError):
    try:
      return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError, OverflowError, OSError):
      return 0


def http_details(error):
  status = int(error.resp.status)
  try:
    detail = json.loads(error.content)['error']
    reason = (detail.get('errors') or [{}])[0].get('reason')
    if not reason:
      reason = next((d['reason'] for d in detail.get('details', [])
                     if 'reason' in d), detail.get('status', status))
    return status, reason, detail.get('message', reason)
  except (ValueError, AttributeError, KeyError, TypeError, IndexError):
    return status, status, 'HTTP request failed'


def _backoff(n, retries, reason, sleep=None, emit=None, minimum=0):
  """Wait with countdown status lines; returns seconds waited."""
  sleep = sleep or time.sleep
  emit = emit if emit is not None else emit_status
  wait = max(minimum, backoff_seconds(n))
  sys.stderr.write(
      '\nTemp error %s. Backing off %s seconds (attempt %s/%s)...\n'
      % (reason, int(wait), n + 1, retries))
  remaining = wait
  while remaining > 0:
    emit({"type": "retry", "state": "rate_limited",
          "reason": str(reason), "attempt": n + 1, "retries": retries,
          "wait_seconds": round(remaining, 1)})
    step = min(5.0, remaining)
    sleep(step)
    remaining -= step
  return wait


RATE_LIMIT_REASONS = ('userRateLimitExceeded', 'rateLimitExceeded')


def callGAPI(service, function, soft_errors=False, throw_reasons=(), retry_reasons=(),
             throw_statuses=(), **kwargs):
  retries = 10
  parameters = kwargs.copy()
  parameters.update(extra_args)
  total_waited = 0.0
  for n in range(1, retries+1):
    cost = 0
    try:
      if function:
        method = getattr(service, function)(**parameters)
      else:
        method = service

      cost = getQuota(method)
      response = method.execute()
      # A successful batch envelope may contain throttled GETs.
      if cost and not isinstance(method, BatchHttpRequest):
        get_quota_limiter().record_result(True)
      return response
    except googleapiclient.errors.MediaUploadSizeError as e:
      sys.stderr.write('\nERROR: %s' % (e))
      if soft_errors:
        sys.stderr.write(' - Giving up.\n')
        return
      sys.exit(1)
    except (OSError,
            socket.timeout,
            socket.gaierror,
            ssl.SSLError,
            httplib2.error.ServerNotFoundError,
            httplib2.error.HttpLib2Error) as e:
      if cost:
        get_quota_limiter().record_result(False)
      if n == retries or total_waited >= MAX_RETRY_WAIT_SECONDS:
        sys.stderr.write('\nNetwork error after %s attempts: %s\n' % (n, type(e).__name__))
        if soft_errors:
          return
        sys.exit(4)
      total_waited += _backoff(n, retries, type(e).__name__)
      continue
    except googleapiclient.errors.HttpError as e:
      http_status, reason, message = http_details(e)
      if http_status in throw_statuses or reason in throw_reasons:
        raise
      decision = retry_decision(http_status, reason, retry_reasons)
      if getattr(globals().get('options'), 'action', None) in ('backup', 'count'):
        # Never echo API response bodies or arbitrary reason fields into GUI logs.
        message = 'Google API request failed'
        if not isinstance(reason, str) or reason not in RETRYABLE_REASONS | DAILY_LIMIT_REASONS:
          reason = http_status
      if cost:
        get_quota_limiter().record_result(False, rate_limited=(
            decision == 'retry' and (http_status == 429 or reason in RATE_LIMIT_REASONS)))
      if decision == 'daily_limit':
        # Not recoverable by waiting minutes: stop clearly. Already
        # exported mail is in the local DB; rerun after the daily quota
        # resets and the incremental backup resumes where it stopped.
        emit_status({"type": "quota", "state": "daily_limit",
                     "reason": str(reason), "wait_seconds": 0})
        sys.stderr.write(
            '\n%s: %s - %s\nDaily Gmail API quota exhausted. '
            'Already-exported mail is saved locally; rerun after the '
            'quota resets to resume without re-downloading.\n'
            % (http_status, message, reason))
        # Daily quota is fatal even for soft-error (batch) callers:
        # continuing would silently skip every remaining batch.
        sys.exit(21)
      if decision == 'retry' and n != retries and \
          total_waited < MAX_RETRY_WAIT_SECONDS:
        delay = retry_after(e)
        if max(delay, backoff_seconds(n, lambda: 1)) > MAX_RETRY_WAIT_SECONDS - total_waited:
          sys.exit('Retry-After exceeds wait budget. Resume later.')
        total_waited += _backoff(n, retries, reason, minimum=delay)
        continue
      if not soft_errors and decision == 'fatal' and http_status in (401, 403):
        _exit_export_auth_error(e, http_status)
      sys.stderr.write('\n%s: %s - %s\n' % (http_status, message, reason))
      if soft_errors:
        sys.stderr.write(' - Giving up.\n')
        return
      sys.exit(int(http_status) if http_status else 1)
    except google.auth.exceptions.RefreshError as e:
      _exit_export_auth_error(e, 403)
      sys.stderr.write('Error: Authentication Token Error - %s' % e)
      sys.exit(403)

def callGAPIpages(service, function, items='items',
 nextPageToken='nextPageToken', page_message=None, message_attribute=None,
 **kwargs):
  pageToken = None
  seen_tokens = set()
  all_pages = list()
  while True:
    this_page = callGAPI(service, function,
      pageToken=pageToken, **kwargs)
    # An empty repeated field may be omitted even on a non-final page.
    # Never reconcile a partial listing against itself as a completed backup.
    if not isinstance(this_page, dict) or not isinstance(this_page.get(items, []), list):
      systemErrorExit(20, 'Invalid API list response. Resume to retry the listing.')
    rows = this_page.get(items, [])
    all_pages.extend(rows)
    if page_message:
      show_message = page_message.replace('%%num_items%%', str(len(rows)))
      show_message = show_message.replace('%%total_items%%', str(len(all_pages)))
      if message_attribute:
        try:
          show_message = show_message.replace('%%first_item%%',
            str(rows[0][message_attribute]))
          show_message = show_message.replace('%%last_item%%',
            str(rows[-1][message_attribute]))
        except (IndexError, KeyError):
          show_message = show_message.replace('%%first_item%%', '')
          show_message = show_message.replace('%%last_item%%', '')
      rewrite_line(show_message)
    pageToken = this_page.get(nextPageToken)
    if pageToken is None or pageToken == '':
      if page_message:
        sys.stderr.write('\n')
      return all_pages
    if not isinstance(pageToken, str) or pageToken in seen_tokens:
      systemErrorExit(20, 'Invalid or repeated API page token. Resume to retry the listing.')
    seen_tokens.add(pageToken)

VALIDEMAIL_PATTERN = re.compile(r'^[^@]+@[^@]+\.[^@]+$')

def getValidateLoginHint(login_hint):
  if login_hint:
    login_hint = login_hint.strip()
    if VALIDEMAIL_PATTERN.match(login_hint):
      return login_hint
  while True:
    login_hint = input('\nWhat is your Google Workspace admin email address? ').strip()
    if VALIDEMAIL_PATTERN.match(login_hint):
      return login_hint
    print('Error: that is not a valid email address')

def percentage(part, whole):
  return '{0:.2f}'.format(100 * float(part)/float(whole))

def shorten_url(long_url):
  simplehttp = _createHttpObj(timeout=10)
  url_shortnr = 'https://gyb-shortn.jaylee.us/create'
  headers = {'Content-Type': 'application/json',
             'User-Agent': getGYBVersion(' | ')}
  try:
    resp, content = simplehttp.request(url_shortnr, 'POST',
            f'{{"long_url": "{long_url}"}}', headers=headers)
  except Exception as e:
    return long_url
  if resp.status != 200:
    return long_url
  try:
    return json.loads(content).get('short_url', long_url)
  except Exception as e:
    print(content)
    return long_url

def _localhost_to_ip():
    '''returns IPv4 or IPv6 loopback address which localhost resolves to.
       If localhost does not resolve to valid loopback IP address then returns
       127.0.0.1'''
    # TODO gethostbyname() will only ever return ipv4
    # find a way to support IPv6 here and get preferred IP
    # note that IPv6 may be broken on some systems also :-(
    # for now IPv4 should do.
    local_ip = socket.gethostbyname('localhost')
    local_ipaddress = ipaddress.ip_address(local_ip)
    ip4_local_range = ipaddress.ip_network('127.0.0.0/8')
    ip6_local_range = ipaddress.ip_network('::1/128')
    if local_ipaddress not in ip4_local_range and \
       local_ipaddress not in ip6_local_range:
           local_ip = '127.0.0.1'
    return local_ip

class PrivateCallbackHandler(wsgiref.simple_server.WSGIRequestHandler):
    def log_message(self, format, *args):
        # OAuth redirects contain a single-use code in the query string.
        pass


def _wait_for_http_client(d):
    wsgi_app = google_auth_oauthlib.flow._RedirectWSGIApp(MESSAGE_LOCAL_SERVER_SUCCESS)
    wsgiref.simple_server.WSGIServer.allow_reuse_address = False
    # Convert hostn to IP since apparently binding to the IP
    # reduces odds of firewall blocking us
    local_ip = _localhost_to_ip()
    for port in range(8080, 8099):
        try:
            local_server = wsgiref.simple_server.make_server(
              local_ip,
              port,
              wsgi_app,
              handler_class=PrivateCallbackHandler
              )
            break
        except OSError:
            pass
    redirect_uri_format = (
        "http://{}:{}/" if d['trailing_slash'] else "http://{}:{}"
    )
    # provide redirect_uri to main process so it can formulate auth_url
    d['redirect_uri'] = redirect_uri_format.format(*local_server.server_address)
    # wait until main process provides auth_url
    # so we can open it in web browser.
    while 'auth_url' not in d:
        time.sleep(0.1)
    if d['open_browser']:
        webbrowser.open(d['auth_url'], new=1, autoraise=True)
    local_server.handle_request()
    authorization_response = wsgi_app.last_request_uri.replace("http", "https")
    d['code'] = authorization_response
    local_server.server_close()

def _console_auth_available():
    # Windowed (PyInstaller) builds and GUI-launched cores have no usable
    # console: stdin is None or a pipe, and fd 0 may not exist at all.
    # In that case only the localhost HTTP callback can deliver the code.
    if os.environ.get('GYB_NO_CONSOLE_AUTH', '').lower() in ('1', 'true', 'yes'):
        return False
    stdin = getattr(sys, 'stdin', None)
    if stdin is None:
        return False
    try:
        return bool(stdin.isatty())
    except Exception:
        return False

def _wait_for_user_input(d):
    try:
        sys.stdin = open(0)
        code = input(MESSAGE_CONSOLE_AUTHORIZATION_CODE)
    except (OSError, EOFError, ValueError):
        # No console to paste into; exit quietly. run_dual only starts
        # this process when a console exists, so this is just a guard.
        return
    d['code'] = code

MESSAGE_CONSOLE_AUTHORIZATION_PROMPT = '''\nGo to the following link in your browser:
\n\t{url}\n
IMPORTANT: If you get a browser error that the site can't be reached AFTER you
click the Allow button, copy the URL from the browser where the error occurred
and paste that here instead.
'''
MESSAGE_CONSOLE_AUTHORIZATION_CODE = 'Enter verification code or browser URL: '
MESSAGE_LOCAL_SERVER_SUCCESS = ('The authentication flow has completed. You may'
                                ' close this browser window and return to GYB.')

MESSAGE_AUTHENTICATION_COMPLETE = ('\nThe authentication flow has completed.\n')

class ShortURLFlow(google_auth_oauthlib.flow.InstalledAppFlow):
    def authorization_url(self, **kwargs):
        long_url, state = super(ShortURLFlow, self).authorization_url(**kwargs)
        short_url = shorten_url(long_url)
        return short_url, state


    def run_dual(self,
                 use_console_flow,
                 authorization_prompt_message='',
                 console_prompt_message='',
                 web_success_message='',
                 open_browser=True,
                 redirect_uri_trailing_slash=True,
                 **kwargs):
        if sys.platform == 'darwin':
            multiprocessing.set_start_method('fork')
        mgr = multiprocessing.Manager()
        d = mgr.dict()
        d['trailing_slash'] = redirect_uri_trailing_slash
        d['open_browser'] = use_console_flow
        console_auth = _console_auth_available()
        http_client = multiprocessing.Process(target=_wait_for_http_client,
                                              args=(d,))
        user_input = None
        if console_auth:
            user_input = multiprocessing.Process(target=_wait_for_user_input,
                                                 args=(d,))
        http_client.start()
        # we need to wait until web server starts on avail port
        # so we know redirect_uri to use
        while 'redirect_uri' not in d:
            time.sleep(0.1)
        self.redirect_uri = d['redirect_uri']
        d['auth_url'], _ = self.authorization_url(**kwargs)
        print(MESSAGE_CONSOLE_AUTHORIZATION_PROMPT.format(url=d['auth_url']))
        if user_input is not None:
            user_input.start()
        userInput = False
        while True:
            time.sleep(0.1)
            if not http_client.is_alive():
                if user_input is not None:
                    user_input.terminate()
                break
            elif user_input is not None and not user_input.is_alive():
                userInput = True
                http_client.terminate()
                break
        while True:
            code = d.get('code')
            if not code:
                sys.exit('OAuth authorization did not complete: '
                         'no authorization code was received.')
            if code.startswith('http'):
                parsed_url = urlparse(code)
                parsed_params = parse_qs(parsed_url.query)
                code = parsed_params.get('code', [None])[0]
            try:
                kwargs = {'code': code}
                if os.environ.get('GOOGLE_API_CLIENT_CERTIFICATE') and \
                   os.environ.get('GOOGLE_API_CLIENT_PRIVATE_KEY'):
                       cert, key, _ = get_cert_files()
                       kwargs['cert'] = (cert, key)
                self.fetch_token(**kwargs)
                break
            except Exception as e:
                if not userInput:
                    sys.exit('OAuth token exchange failed: ' + type(e).__name__)
                print('OAuth exchange failed. Check the code and try again.')
                _wait_for_user_input(d)
        if getattr(sys, 'stdout', None) is not None:
            sys.stdout.write(MESSAGE_AUTHENTICATION_COMPLETE)
        return self.credentials

def _run_oauth_flow(client_id, client_secret, scopes, access_type, login_hint=None,
                    consent=False, local_server=False):
    token_uri = 'https://oauth2.googleapis.com/token'
    if os.environ.get('GOOGLE_API_CLIENT_CERTIFICATE') and \
       os.environ.get('GOOGLE_API_CLIENT_PRIVATE_KEY'):
           token_uri = 'https://oauth2.mtls.googleapis.com/token'
    client_config = {
      'installed': {
        'client_id': client_id, 'client_secret': client_secret,
        'redirect_uris': ['http://localhost', 'urn:ietf:wg:oauth:2.0:oob'],
        'auth_uri': 'https://accounts.google.com/o/oauth2/v2/auth',
        'token_uri': token_uri
        }
      }
    flow_class = google_auth_oauthlib.flow.InstalledAppFlow if local_server else ShortURLFlow
    flow = flow_class.from_client_config(client_config, scopes, autogenerate_code_verifier=True)
    kwargs = {'access_type': access_type}
    if consent:
        kwargs['prompt'] = 'consent'
    if login_hint:
        kwargs['login_hint'] = login_hint
    # Needs to be set so oauthlib doesn't puke when Google changes our scopes
    os.environ['OAUTHLIB_RELAX_TOKEN_SCOPE'] = 'true'
    if local_server:
        # The desktop login must not send the OAuth URL to a URL shortener.
        # Use a private loopback callback, without a console or helper processes.
        flow.run_local_server(host='127.0.0.1', port=0, timeout_seconds=300,
                              authorization_prompt_message=None,
                              success_message='Google authorization received. Return to MailVault.', **kwargs)
    else:
        flow.run_dual(use_console_flow=True, **kwargs)
    return flow.credentials

def _operator_email(source, login_hint):
  """Best-effort operator address for display/binding; never a secret."""
  id_token = getattr(source, 'id_token', None)
  if id_token:
    try:
      import base64
      payload = id_token.split('.')[1]
      payload += '=' * (-len(payload) % 4)
      claims = json.loads(base64.urlsafe_b64decode(payload))
      if claims.get('email'):
        return claims['email']
    except Exception:
      pass
  return login_hint or ''


def _remembered_source(record, config_dir, service_account, notify):
  """Refresh a DPAPI-stored operator login; None means use the browser."""
  if record is None:
    return None
  if not remember.binding_matches(record, service_account):
    notify('已记住的登录与当前服务账号不匹配，请重新授权。')
    return None
  source = remember.operator_credentials(record)
  http = _createHttpObj(timeout=30)
  try:
    source.refresh(google_auth_httplib2.Request(http))
  except Exception as exc:
    if oauth_login_invalid(exc):
      remember.clear_login(config_dir)
      notify('已记住的登录已失效，请重新授权。')
    else:
      raise LoginRefreshError(transport_failure_reason(exc)) from None
    return None
  finally:
    http.close()
  who = record.get('operator_email') or ''
  notify('已使用记住的登录' + ('（%s）' % who if who else '') + '，无需重新授权。')
  return source


class LoginRequiredError(Exception):
  """No usable remembered login; authorize on the GUI auth page."""


class LoginRefreshError(Exception):
  """The saved login could not be refreshed. Its validity is unknown.

  ``reason`` is a safe transport category (see transport_failure_reason),
  never exception text, so the GUI log can say which layer failed.
  """

  def __init__(self, reason=''):
    super().__init__(reason)
    self.reason = reason


class LoginStorageError(Exception):
  """A desktop credential could not be protected or saved."""


def getCloudCredentials(login_hint, renewable=False, *, local_server=False,
                        remember_dir=None, service_account=None, notify=None,
                        require_remembered=False):
  scope = remember.CLOUD_SCOPE
  client_id = remember.OPERATOR_CLIENT_ID
  client_secret = remember.OPERATOR_CLIENT_SECRET
  if not renewable:
    return _run_oauth_flow(client_id, client_secret, scope, 'online', login_hint)
  if require_remembered and not (remember_dir and service_account):
    raise LoginRequiredError(
        '[login_required] 尚未登录，请到「账号与授权」页授权登录。')
  notify = notify or (lambda message: print(message, flush=True))
  # No 'email' scope: Google does not grant it to this client, so every
  # refresh warned "missing scopes email". openid alone suffices; the
  # operator address comes from the id_token claim or login_hint, and a
  # refresh token issued with the old scope set stays valid for this subset.
  scopes = list(remember.OPERATOR_SCOPES)
  known_operator = ''
  if remember_dir and service_account:
    record = remember.load_login(remember_dir)
    source = _remembered_source(record, remember_dir, service_account, notify)
    if source is not None:
      return source
    if require_remembered:
      raise LoginRequiredError(
          '[login_required] 尚未登录或登录已失效，请到「账号与授权」页'
          '点「前往 Google 授权」登录一次，单箱、组织清单与批量共用该登录。')
    if record and remember.binding_matches(record, service_account):
      known_operator = record.get('operator_email') or ''
  # google-auth refreshes this source when renewing the delegated subject.
  # The refresh token stays in memory, except for the opt-in DPAPI store.
  notify('请在系统浏览器中登录 Google 并授权。')
  source = _run_oauth_flow(client_id, client_secret, scopes, 'offline',
                           login_hint, consent=True, local_server=local_server)
  if not source.refresh_token:
    sys.exit('No refresh token issued. Reauthorize before starting the export.')
  if remember_dir and service_account:
    if remember.save_login(
        remember_dir, refresh_token=source.refresh_token,
        operator_email=_operator_email(source, login_hint) or known_operator,
        service_account=service_account):
      notify('登录已记住，下次启动无需重新授权（可在「账号与授权」退出登录）。')
    else:
      raise LoginStorageError
  return source

def getCRMService(login_hint):
  credentials = getCloudCredentials(login_hint)
  httpc = google_auth_httplib2.AuthorizedHttp(credentials, _createHttpObj())
  crm = build(
          'cloudresourcemanager',
          'v1',
          http=httpc,
          cache_discovery=False,
          static_discovery=False,
          discoveryServiceUrl=V2_DISCOVERY_URI,
          num_retries=10)
  return (crm, httpc)

GYB_PROJECT_APIS = 'https://raw.githubusercontent.com/jay0lee/got-your-back/master/project-apis.txt?'
def enableProjectAPIs(project_name, checkEnabled, httpc):
  parent = f'projects/{project_name}'
  if options.keyless_project:
    apis = ['iam.googleapis.com', 'iamcredentials.googleapis.com', 'gmail.googleapis.com']
  else:
    anonhttpc = _createHttpObj()
    headers = {'User-Agent': getGYBVersion(' | ')}
    s, c = anonhttpc.request(GYB_PROJECT_APIS, 'GET', headers=headers)
    if s.status < 200 or s.status > 299:
      print('ERROR: tried to retrieve %s but got %s' % (GYB_PROJECT_APIS, s.status))
      sys.exit(0)
    apis = c.decode("utf-8").splitlines()
  serveu = build(
          'serviceusage',
          'v1',
          http=httpc,
          cache_discovery=False,
          static_discovery=False,
          discoveryServiceUrl=V2_DISCOVERY_URI,
          num_retries=10)
  if checkEnabled:
    enabledServices = callGAPIpages(serveu.services(), 'list', 'services',
                                    parent=parent, filter='state:ENABLED',
                                    fields='nextPageToken,services(name)')
    for enabled in enabledServices:
      service_name = enabled.get('name', '').split('/')[-1]
      if service_name in apis:
        print(' API %s already enabled...' % service_name)
        apis.remove(service_name)
      elif service_name:
        print(' API %s (non-GYB) is enabled (which is fine)' % service_name)
  for api in apis:
    while True:
      print(' enabling API %s...' % api)
      service_name = f'{parent}/services/{api}'
      try:
        callGAPI(serveu.services(), 'enable',
                 throw_reasons=['failedPrecondition'],
                 name=service_name)
        break
      except googleapiclient.errors.HttpError as e:
        print('\nThere was an error enabling %s. Please resolve error as described below:' % api)
        print
        print('\n%s\n' % e)
        print
        input('Press enter once resolved and we will try enabling the API again.')

def writeFile(filename, data, mode='wb', continueOnError=False, displayError=True):
  if isinstance(data, str):
    data = data.encode('utf-8')
  try:
    with open(os.path.expanduser(filename), mode) as f:
      f.write(data)
    return True
  except IOError as e:
    if continueOnError:
      if displayError:
        stderrErrorMsg(e)
      return False
    systemErrorExit(6, e)

def _createClientSecretsOauth2service(projectId):

  def _checkClientAndSecret(client_id, client_secret):
    url = 'https://www.googleapis.com/oauth2/v4/token'
    post_data = {'client_id': client_id, 'client_secret': client_secret,
                 'code': 'ThisIsAnInvalidCodeOnlyBeingUsedToTestIfClientAndSecretAreValid',
                 'redirect_uri': 'urn:ietf:wg:oauth:2.0:oob', 'grant_type': 'authorization_code'}
    headers = {'Content-type': 'application/x-www-form-urlencoded',
               'User-Agent': getGYBVersion(' | ')}
    anonhttpc = _createHttpObj()
    _, content = anonhttpc.request(url, 'POST', urlencode(post_data), headers=headers)
    try:
      content = json.loads(content.decode('utf-8'))
    except ValueError:
      print('Unknown error: %s' % content)
      return False
    if not 'error' in content or not 'error_description' in content:
      print('Unknown error: %s' % content)
      return False
    if content['error'] == 'invalid_grant':
      return True
    if content['error_description'] == 'The OAuth client was not found.':
      print('Ooops!!\n\n%s\n\nIs not a valid client ID. Please make sure you are following the directions exactly and that there are no extra spaces in your client ID.' % client_id)
      return False
    if content['error_description'] == 'Unauthorized':
      print('Ooops!!\n\n%s\n\nIs not a valid client secret. Please make sure you are following the directions exactly and that there are no extra spaces in your client secret.' % client_secret)
      return False
    print('Unknown error: %s' % content)
    return False

  console_credentials_url = f'https://console.cloud.google.com/apis/credentials/oauthclient?project={projectId}'
  while True:
    print('''Please go to:

%s

1. Enter "GYB" for "Application name".
2. Leave other fields blank. Click "Save" button.
3. Choose "Desktop app". Enter a desired value for "Name". Click the blue "Create" button.
4. Copy your "client ID" value.
''' % console_credentials_url)
# If you use Firefox to copy the Client ID and Secret, the data has leading and trailing newlines
# The first input will get the leading newline, thus we have to issue another input to get the data
# If the newlines are not present, the data is correctly read with the first input
    client_id = input('Enter your Client ID: ').strip()
    if not client_id:
      client_id = input().strip()
    print('\nNow go back to your browser and copy your client secret.')
    client_secret = input('Enter your Client Secret: ').strip()
    if not client_secret:
      client_secret = input().strip()
    client_valid = _checkClientAndSecret(client_id, client_secret)
    if client_valid:
      break
    print()
  cs_data = '''{
    "installed": {
        "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "client_id": "%s",
        "client_secret": "%s",
        "project_id": "%s",
        "redirect_uris": ["urn:ietf:wg:oauth:2.0:oob", "http://localhost"],
        "token_uri": "https://accounts.google.com/o/oauth2/token"
    }
}''' % (client_id, client_secret, projectId)
  client_secrets_file = os.path.join(options.config_folder, 'client_secrets.json')
  writeFile(client_secrets_file, cs_data, continueOnError=False)

PROJECTID_PATTERN = re.compile(r'^[a-z][a-z0-9-]{4,28}[a-z0-9]$')
PROJECTID_FORMAT_REQUIRED = '[a-z][a-z0-9-]{4,28}[a-z0-9]'
def _getLoginHintProjects():
  login_hint = options.email
  pfilter = options.gmail_search
  if not pfilter:
    pfilter = 'current'
  elif pfilter.lower() == 'all':
    pfilter = None
  elif pfilter.lower() == 'gyb':
    pfilter = 'id:gyb-project-*'
  elif PROJECTID_PATTERN.match(pfilter):
    pfilter = 'id:{0}'.format(pfilter)
  else:
    print('ERROR: delete-projects action requires --email and a project --search argument')
    sys.exit(3)
  login_hint = getValidateLoginHint(login_hint)
  crm, _ = getCRMService(login_hint)
  client_secrets_file = os.path.join(options.config_folder, 'client_secrets.json')
  if pfilter == 'current':
    cs_data = readFile(client_secrets_file, mode='rb', continueOnError=True, displayError=True, encoding=None)
    if not cs_data:
      systemErrorExit(14, 'Your client secrets file:\n\n%s\n\nis missing. Please recreate the file.' % client_secrets_file)
    try:
      cs_json = json.loads(cs_data)
      projects = [{'projectId': cs_json['installed']['project_id']}]
    except (ValueError, IndexError, KeyError):
      print('The format of your client secrets file:\n\n%s\n\nis incorrect. Please recreate the file.' % client_secrets_file)
  else:
    projects = _getProjects(crm, pfilter)
  return (crm, login_hint, projects)

def systemErrorExit(code=1, error_text='Unknown Error'):
  print('ERROR: %s' % error_text)
  sys.exit(code)

def _getProjects(crm, pfilter):
  return callGAPIpages(crm.projects(), 'list', 'projects', filter=pfilter)

def doDelProjects():
  crm, login_hint, projects = _getLoginHintProjects()
  count = len(projects)
  print('User: {0}, Delete {1} Projects'.format(login_hint, count))
  i = 0
  for project in projects:
    i += 1
    projectId = project['projectId']
    callGAPI(crm.projects(), 'delete', projectId=projectId, soft_errors=True)
    print('  Project: {0} Deleted ({1}/{2})'.format(projectId, i, count))

def setProjectConsentScreen(httpObj, projectId, login_hint):
    print('Setting project consent screen...')
    iap = buildGAPIObject('iap', httpObj)
    body = {'applicationTitle': 'GYB', 'supportEmail': login_hint}
    throw_reasons = ['badRequest', '400', 400]
    try:
        callGAPI(iap.projects().brands(),
                  'create',
                  parent=f'projects/{projectId}',
                  body=body,
                  throw_reasons=throw_reasons)
    except googleapiclient.errors.HttpError:
        pass

def doCreateProject():
  service_account_file = os.path.join(options.config_folder, 'oauth2service.json')
  client_secrets_file = os.path.join(options.config_folder, 'client_secrets.json')
  for a_file in [service_account_file, client_secrets_file]:
    if os.path.exists(a_file):
      print('File %s already exists. Please delete or rename it before attempting to create another project.' % a_file)
      sys.exit(5)
  login_hint = options.email
  login_domain = login_hint[login_hint.find('@')+1:]
  crm, httpc = getCRMService(login_hint)
  project_id = 'gyb-project'
  for i in range(3):
    project_id += '-%s' % ''.join(random.choice(string.digits + string.ascii_lowercase) for i in range(3))
  project_name = 'project:%s' % project_id
  body = {'projectId': project_id, 'name': 'Got Your Back Project'}
  while True:
    create_again = False
    print('Creating project "%s"...' % body['name'])
    create_operation = callGAPI(crm.projects(), 'create',
                                body=body)
    operation_name = create_operation['name']
    time.sleep(5) # Google recommends always waiting at least 5 seconds
    for i in range(1, 5):
      print('Checking project status...')
      status = callGAPI(crm.operations(), 'get',
                        name=operation_name)
      if 'error' in status:
        if status['error'].get('message', '') == 'No permission to create project in organization':
          print('Hmm... Looks like you have no rights to your Google Cloud Organization.')
          if options.keyless_project:
            sys.exit('Project creation permission required')
          print('Attempting to fix that...')
          getorg = callGAPI(crm.organizations(), 'search',
                            body={'filter': 'domain:%s' % login_domain})
          try:
            organization = getorg['organizations'][0]['name']
            print('Your organization name is %s' % organization)
          except (KeyError, IndexError):
            print('you have no rights to create projects for your organization and you don\'t seem to be a super admin! Sorry, there\'s nothing more I can do.')
            sys.exit(3)
          org_policy = callGAPI(crm.organizations(), 'getIamPolicy',
                                resource=organization, body={})
          if 'bindings' not in org_policy:
            org_policy['bindings'] = []
            print('Looks like no one has rights to your Google Cloud Organization. Attempting to give you create rights...')
          else:
            print('The following rights seem to exist:')
            for a_policy in org_policy['bindings']:
              if 'role' in a_policy:
                print(' Role: %s' % a_policy['role'])
              if 'members' in a_policy:
                print(' Members:')
                for member in a_policy['members']:
                  print('  %s' % member)
              print
          my_role = 'roles/resourcemanager.projectCreator'
          print('Giving %s the role of %s...' % (login_hint, my_role))
          org_policy['bindings'].append({'role': my_role, 'members': ['user:%s' % login_hint]})
          callGAPI(crm.organizations(), 'setIamPolicy',
                   resource=organization, body={'policy': org_policy})
          create_again = True
          break
        try:
          if status['error']['details'][0]['violations'][0]['description'] == 'Callers must accept Terms of Service':
            print('''Please go to:
https://console.cloud.google.com/start
and accept the Terms of Service (ToS). As soon as you've accepted the ToS popup, you can return here and press enter.''')
            input()
            create_again = True
            break
        except (IndexError, KeyError):
          pass
        print(status)
        sys.exit(1)
      if status.get('done', False):
        break
      sleep_time = i ** 2
      print('Project still being created. Sleeping %s seconds' % sleep_time)
      time.sleep(sleep_time)
    if create_again:
      continue
    if not status.get('done', False):
      print('Failed to create project: %s' % status)
      sys.exit(1)
    elif 'error' in status:
      print(status['error'])
      sys.exit(2)
    break
  print('Project ID:', project_id)
  enableProjectAPIs(project_id, False, httpc)
  iam = build(
          'iam',
          'v1',
          http=httpc,
          cache_discovery=False,
          static_discovery=False,
          discoveryServiceUrl=V2_DISCOVERY_URI,
          num_retries=10)
  print('Creating Service Account')
  sa_body = {
             'accountId': project_id,
             'serviceAccount': {
               'displayName': 'GYB Project Service Account'
             }
            }
  service_account = callGAPI(iam.projects().serviceAccounts(), 'create',
                             name='projects/%s' % project_id,
                             body=sa_body)
  if options.keyless_project:
    print('Service account:', service_account['email'])
    print('Domain delegation client ID:', service_account['oauth2ClientId'])
    print('Configure IAM signJwt and Gmail read-only domain-wide delegation.')
    return
  key_body = {
              'privateKeyType': 'TYPE_GOOGLE_CREDENTIALS_FILE',
              'keyAlgorithm': 'KEY_ALG_RSA_2048'
             }
  key = callGAPI(iam.projects().serviceAccounts().keys(), 'create',
                 name=service_account['name'], body=key_body, retry_reasons=[404])
  oauth2service_data = base64.b64decode(key['privateKeyData'])
  writeFile(service_account_file, oauth2service_data, continueOnError=False)
  setProjectConsentScreen(httpc, project_id, login_hint)
  _createClientSecretsOauth2service(project_id)
  print('That\'s it! Your GYB Project is created and ready to use.')

API_SCOPE_MAPPING = {
  'email': ['https://www.googleapis.com/auth/userinfo.email'],
  'drive': ['https://www.googleapis.com/auth/drive.appdata',],
  'gmail': ['https://mail.google.com/',],
  'groupsmigration': ['https://www.googleapis.com/auth/apps.groups.migration',],
}

MESSAGE_INSTRUCTIONS_OAUTH2SERVICE_JSON = 'Please run\n\ngyb --action create-project\ngyb --action check-service-account\n\nto create and configure a service account.'
def getSvcAcctCredentials(scopes, act_as):
  try:
    json_string = readFile(os.path.join(options.config_folder, 'oauth2service.json'), continueOnError=True, displayError=True)
    if not json_string:
      print(MESSAGE_INSTRUCTIONS_OAUTH2SERVICE_JSON)
      systemErrorExit(6, None)
    sa_info = json.loads(json_string)
    credentials = google.oauth2.service_account.Credentials.from_service_account_info(sa_info)
    credentials = credentials.with_scopes(scopes)
    credentials = credentials.with_subject(act_as)
    request = google_auth_httplib2.Request(_createHttpObj())
    credentials.refresh(request)
    return credentials
  except (ValueError, KeyError):
    print(MESSAGE_INSTRUCTIONS_OAUTH2SERVICE_JSON)
    systemErrorExit(6, 'oauth2service.json is invalid.')

def getSvcAccountClientId():
  try:
    json_string = readFile(os.path.join(options.config_folder, 'oauth2service.json'), continueOnError=True, displayError=True)
    if not json_string:
      print(MESSAGE_INSTRUCTIONS_OAUTH2SERVICE_JSON)
      systemErrorExit(6, None)
    sa_info = json.loads(json_string)
    client_id = sa_info.get('client_id')
    if not client_id:
      print(MESSAGE_INSTRUCTIONS_OAUTH2SERVICE_JSON)
      systemErrorExit(6, None)
    return client_id
  except (ValueError, KeyError):
    print(MESSAGE_INSTRUCTIONS_OAUTH2SERVICE_JSON)
    systemErrorExit(6, 'oauth2service.json is invalid.')

def doCheckServiceAccount():
  print(f'Checking service account DwD for {options.email}...')
  all_scopes = []
  for _, scopes in API_SCOPE_MAPPING.items():
    for scope in scopes:
      if scope not in all_scopes:
        all_scopes.append(scope)
  all_scopes.sort()
  all_scopes_pass = True
  client_id = getSvcAccountClientId()
  oa2 = buildGAPIObject('oauth2', httpc=_createHttpObj())
  for scope in all_scopes:
    try:
      credentials = getSvcAcctCredentials([scope, 'https://www.googleapis.com/auth/userinfo.email'], options.email)
      granted_scopes = callGAPI(oa2, 'tokeninfo', access_token=credentials.token)
      if scope in granted_scopes['scope'].split(' ') and \
         granted_scopes.get('email', '').lower() == options.email.lower():
        result = 'PASS'
      else:
        result = 'FAIL'
        all_scopes_pass = False
    except httplib2.ServerNotFoundError as e:
      print(e)
      sys.exit(4)
    except google.auth.exceptions.RefreshError:
      result = 'FAIL'
      all_scopes_pass = False
    print(' Scope: {0:60} {1}'.format(scope, result))
  if all_scopes_pass:
    print('\nAll scopes passed!\nService account %s is fully authorized.' % client_id)
    return
  user_domain = options.email[options.email.find('@')+1:]
  long_url = ('https://admin.google.com/ac/owl/domainwidedelegation'
                    f'?clientScopeToAdd={",".join(all_scopes)}'
                    f'&clientIdToAdd={client_id}&overwriteClientId=true')
  short_url = shorten_url(long_url)
  scopes_failed = f'''
Some scopes failed! To authorize them, please go to:

  {short_url}

You will be redirected to the Google Workspace admin console. The Client Name and API
Scopes fields will be pre-populated. Please click Authorize to allow these
scopes access. After authorizing it may take some time for this test to pass so
go grab a cup of coffee and then try this command again.
'''
  print(scopes_failed)
  sys.exit(3)

def ensure_checksums(conn):
  conn.execute("""CREATE TABLE IF NOT EXISTS eml_checksums (
                  uid TEXT PRIMARY KEY, sha256 TEXT NOT NULL)""")


def message_is_backed_up(message_num, sqlcur, sqlconn, backup_folder, verified=None,
                         signatures=None):
  row = sqlcur.execute("""SELECT message_filename FROM uids NATURAL JOIN messages
                          WHERE uid = ?""", (message_num,)).fetchone()
  if not row:
    return False
  path = os.path.join(backup_folder, row[0])
  if not os.path.isfile(path):
    return False
  signature = gyb_history.signature(path)
  if not signature[0]:
    return False
  # Older databases have no digests. Do not manufacture a trusted digest
  # from an unverified legacy file or force a full historical redownload.
  if sqlcur.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='eml_checksums'").fetchone():
    expected = sqlcur.execute("SELECT sha256 FROM eml_checksums WHERE uid=?",
                              (message_num,)).fetchone()
    if expected:
      digest = hashlib.sha256()
      with open(path, 'rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
          digest.update(chunk)
      if digest.hexdigest() != expected[0]:
        return False
  if signatures is not None:
    signatures[message_num] = signature
  if verified:
    verified(signature[0])
  return True


def _sync_directory(directory):
  """Persist the rename on filesystems that support directory fsync."""
  if not hasattr(os, 'O_DIRECTORY'):
    return
  try:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
      os.fsync(fd)
    finally:
      os.close(fd)
  except OSError as exc:
    # E.g. write-only directories and filesystems without directory fsync.
    # Propagate real storage errors (including ENOSPC and EIO).
    if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EACCES, errno.EPERM):
      raise


def write_eml(path, data):
  directory = os.path.dirname(path)
  os.makedirs(directory, exist_ok=True)
  tmp = tempfile.NamedTemporaryFile(dir=directory, suffix='.part', delete=False)
  try:
    with tmp:
      tmp.write(data)
      tmp.flush()
      os.fsync(tmp.fileno())
    os.replace(tmp.name, path)
    _sync_directory(directory)
  finally:
    if os.path.exists(tmp.name):
      os.unlink(tmp.name)


def get_db_settings(sqlcur):
  try:
    sqlcur.execute('SELECT name, value FROM settings')
    db_settings = dict(sqlcur) 
    return db_settings
  except sqlite3.OperationalError as e:
    if e.message == 'no such table: settings':
      print("\n\nSorry, this version of GYB requires version %s of the \
database schema. Your backup folder database does not have a version."
 % (__db_schema_version__))
      sys.exit(6)
    else: 
      print("%s" % e)

def check_db_settings(db_settings, action, user_email_address):
  if (db_settings['db_version'] < __db_schema_min_version__  or
      db_settings['db_version'] > __db_schema_version__):
    print("\n\nSorry, this backup folder was created with version %s of the \
database schema while GYB %s requires version %s - %s for restores"
% (db_settings['db_version'], __version__, __db_schema_min_version__,
__db_schema_version__))
    sys.exit(4)

  # Only restores are allowed to use a backup folder started with another
  # account (can't allow 2 Google Accounts to backup/estimate from same folder)
  if action not in ['restore', 'restore-group', 'restore-mbox']:
    if user_email_address.lower() != db_settings['email_address'].lower():
      print("\n\nSorry, this backup folder should only be used with the %s \
account that it was created with for incremental backups. You specified the\
 %s account" % (db_settings['email_address'], user_email_address))
      sys.exit(5)

def convertDB(sqlconn, uidvalidity, oldversion):
  print("Converting database")
  try:
    with sqlconn:
      if oldversion < '3':
        # Convert to schema 3
        sqlconn.executescript('''
          BEGIN;
          CREATE TABLE uids 
              (message_num INTEGER, uid INTEGER PRIMARY KEY); 
          INSERT INTO uids (uid, message_num) 
               SELECT message_num as uid, message_num FROM messages;
          CREATE INDEX labelidx ON labels (message_num);
          CREATE INDEX flagidx ON flags (message_num);
        ''')
      if oldversion < '4':
        # Convert to schema 4
        sqlconn.execute('''
          ALTER TABLE messages ADD COLUMN rfc822_msgid TEXT;
        ''')
      if oldversion < '5':
        # Convert to schema 5
        sqlconn.executescript('''
          DROP INDEX labelidx;
          DROP INDEX flagidx;
          CREATE UNIQUE INDEX labelidx ON labels (message_num, label);
          CREATE UNIQUE INDEX flagidx ON flags (message_num, flag);
        ''')
      if oldversion < '6':
        # Convert to schema 6
        getMessageIDs(sqlconn, options.local_folder)
        rebuildUIDTable(sqlconn)
      sqlconn.executemany('REPLACE INTO settings (name, value) VALUES (?,?)',
                        (('uidvalidity',uidvalidity), 
                         ('db_version', __db_schema_version__)) )   
      sqlconn.commit()
  except sqlite3.OperationalError as e:
      print("Conversion error: %s" % e.message)

  print("GYB database converted to version %s" % __db_schema_version__)

def getMessageIDs (sqlconn, backup_folder):   
  sqlcur = sqlconn.cursor()
  header_parser = email.parser.HeaderParser()
  for message_num, filename in sqlconn.execute('''
               SELECT message_num, message_filename FROM messages 
                      WHERE rfc822_msgid IS NULL'''):
    message_full_filename = os.path.join(backup_folder, filename)
    if os.path.isfile(message_full_filename):
      with open(message_full_filename, 'r') as f:
        msgid = header_parser.parse(f, True).get('message-id') or '<DummyMsgID>'
      sqlcur.execute(
          'UPDATE messages SET rfc822_msgid = ? WHERE message_num = ?',
                     (msgid, message_num))
  sqlconn.commit()
 
def rebuildUIDTable(sqlconn):
  pass

suffixes = ['b', 'kb', 'mb', 'gb', 'tb', 'pb']
def humansize(myobject):
  if isinstance(myobject, (str, bytes)):
    nbytes = os.stat(myobject).st_size
  else:
    nbytes = myobject
  if nbytes == 0: return '0 B'
  i = 0
  while nbytes >= 1024 and i < len(suffixes)-1:
    nbytes /= 1024.
    i += 1
  f = ('%.2f' % nbytes).rstrip('0').rstrip('.')
  return '%s%s' % (f, suffixes[i])

def doesTokenMatchEmail():
  auth_as = options.use_admin if options.use_admin else options.email
  oa2 = buildGAPIObject('oauth2')
  user_info = callGAPI(oa2.userinfo(), 'get',
    fields='email')
  if user_info['email'].lower() == auth_as.lower():
    return True
  print("Error: you did not authorize the OAuth token in the browser with the \
%s Google Account. Please make sure you are logged in to the correct account \
when authorizing the token in the browser." % auth_as)
  cfgFile = os.path.join(options.config_folder, '%s.cfg' % auth_as)
  os.remove(cfgFile)
  return False

def rewrite_line(mystring):
  if not options.debug:
    print(' ' * 80, end='\r')
  else:
    print()
  print(mystring, end='\r')

def _uninitialized_backup_db(sqlconn):
  # A killed worker can leave an empty file. Before transactional schema
  # creation, only the first CREATE TABLE could also survive by itself.
  objects = sqlconn.execute(
      "SELECT type, name FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'").fetchall()
  return not objects or (
      objects == [('table', 'settings')] and
      [col[1] for col in sqlconn.execute('PRAGMA table_info(settings)')] == ['name', 'value'] and
      not sqlconn.execute('SELECT 1 FROM settings LIMIT 1').fetchone())


def initializeDB(sqlconn, email):
  # sqlite3's legacy transaction mode starts transactions on DML, not DDL.
  if not sqlconn.in_transaction:
    sqlconn.execute('BEGIN')
  sqlconn.execute('''CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT);''')
  sqlconn.execute('''INSERT INTO settings (name, value) VALUES (?, ?);''',
       ('email_address', email))
  sqlconn.execute('''INSERT INTO settings (name, value) VALUES (?, ?);''',
       ('db_version', __db_schema_version__))
  sqlconn.execute('''CREATE TABLE messages(message_num INTEGER PRIMARY KEY,
                         message_filename TEXT,
                         message_internaldate TIMESTAMP);''')
  sqlconn.execute('''CREATE TABLE labels (message_num INTEGER, label TEXT);''')
  sqlconn.execute('''CREATE TABLE uids (message_num INTEGER, uid TEXT PRIMARY KEY);''')
  sqlconn.execute('''CREATE UNIQUE INDEX labelidx ON labels (message_num, label);''')
  sqlconn.commit()

def labelIdsToLabels(labelIds):
  global allLabelIds, gmail
  labels = list()
  for labelId in labelIds:
    if labelId not in allLabelIds:
      # refresh allLabelIds from Google
      label_results = callGAPI(gmail.users().labels(), 'list',
        userId='me', fields='labels(name,id,type)')
      allLabelIds = dict()
      for a_label in label_results['labels']:
        if a_label['type'] == 'system':
          allLabelIds[a_label['id']] = a_label['id']
        else:
          allLabelIds[a_label['id']] = a_label['name']
    try:
      labels.append(allLabelIds[labelId])
    except KeyError:
      pass
  return labels

def createLabel(label_name):
  global allLabels
  if label_name in allLabels:
    sys.stderr.write(f'WARNING: refusing to recreate existing label {label_name}\n')
    return
  rewrite_line(f'Creating label {label_name}')
  body = {'labelListVisibility': 'labelShow',
          'messageListVisibility': 'show',
          'name': label_name}
  label_results = None
  try:
    label_results = callGAPI(gmail.users().labels(), 'create',
                             body=body, userId='me', fields='id',
                             throw_reasons=['aborted'])
    allLabels[label_name] = label_results['id']
  except googleapiclient.errors.HttpError as e:
    sys.stderr.write(f'WARNING: failed to create (existing?) label {label_name}\n')

def labelsToLabelIds(labels):
  global allLabels
  if len(allLabels) < 1: # first fetch of all labels from Google
    label_results = callGAPI(gmail.users().labels(), 'list',
      userId='me', fields='labels(name,id,type)')
    allLabels = dict()
    for a_label in label_results['labels']:
      if a_label['type'] == 'system':
        allLabels[a_label['id']] = a_label['id']
      else:
        allLabels[a_label['name']] = a_label['id']
  labelIds = list()
  for label in labels:
    # convert language system labels to standard
    label = labellang.mappings.get(label.upper(), label)
    if label.upper() in system_labels:
      labelIds.append(label.upper())
      continue
    base_label = label.split('/')[0]
    if base_label.lower() in reserved_labels and base_label not in allLabels.keys():
      label = '_%s' % (label)
    if label not in allLabels.keys():
      createLabel(label)
    try:
      labelIds.append(allLabels[label])
    except KeyError:
      pass
    if label.find('/') != -1:
      # make sure to create parent labels for proper nesting
      parent_label = label[:label.rfind('/')]
      while True:
        if not parent_label in allLabels:
          createLabel(parent_label)
        if parent_label.find('/') == -1:
          break
        parent_label = parent_label[:parent_label.rfind('/')]
  return labelIds

def refresh_message(response):
  # Gmail may omit an empty repeated field after removing the last label.
  if 'labelIds' not in response:
    sqlcur.execute('DELETE FROM labels WHERE message_num=(SELECT message_num FROM uids WHERE uid=?)',
                   (response['id'],))
  else:
    labels = labelIdsToLabels(response['labelIds'])
    sqlcur.execute('DELETE FROM current_labels')
    sqlcur.executemany(
         'INSERT INTO current_labels (label) VALUES (?)',
            ((label,) for label in labels))
    sqlcur.execute("""DELETE FROM labels where message_num =
                 (SELECT message_num from uids where uid = ?)
                  AND label NOT IN current_labels""", ((response['id']),))
    sqlcur.execute("""INSERT INTO labels (message_num, label)
          SELECT message_num, label from uids, current_labels
             WHERE uid = ? AND label NOT IN
             (SELECT label FROM labels
                WHERE message_num = uids.message_num)""",
                ((response['id']),))

def restored_message(request_id, response, exception):
  if exception is not None:
    try:
      error = json.loads(exception.content.decode('utf-8'))
      if error['error']['code'] == 400:
        print("\nERROR: %s: %s. Skipping message restore."
          % (error['error']['code'], error['error']['errors'][0]['message']))
        return
    except:
      pass
    raise exception
  else:
    sqlconn.execute(
      '''INSERT OR IGNORE INTO restored_messages (message_num) VALUES (?)''',
      (request_id,))

def purged_message(request_id, response, exception):
  if exception is not None:
    raise exception

def backup_chat(request_id, response, exception):
  if exception is not None:
    print(exception)
    return
  labelIds = response.get('labelIds', [])
  labels = labelIdsToLabels(labelIds)
  message_file_name = "%s.eml" % (response['id'])
  message_time = int(response['internalDate'])/1000
  message_datetime = datetime.datetime.fromtimestamp(message_time)
  message_date = time.gmtime(message_time)
  message = MIMEMultipart("alternative")
  html = base64.urlsafe_b64decode(response['payload']['body'].get('data', '')).decode()
  part = MIMEText(html, "html")
  message.attach(part)
  for header in response['payload'].get('headers', []):
    if header['name'] == 'From':
      message['From'] = header['value']
  message['Date'] = format_datetime(message_datetime)
  thread_id = response.get('threadId')
  message['Message-ID'] = make_msgid(domain='gyb-chat-backup')
  if thread_id not in thread_msgid_map:
    # for each thread_id we create a fake msgid and use it for
    # In-Reply-To. The fake msgid isn't the Message-ID for any
    # real message but using it as In-Reply-To on all messages
    # in the thread lets Gmail properly thread the Chat conversation.
    thread_msgid_map[thread_id] = make_msgid(domain='gyb-chat-backup')
  message['In-Reply-To'] = thread_msgid_map[thread_id]
  try:
    time_for_sqlite = datetime.datetime.fromtimestamp(message_time)
  except (OSError, IOError, OverflowError):
    time_for_sqlite = datetime.datetime.fromtimestamp(86400) # minimal value Win accepts
  message_rel_path = os.path.join(str(message_date.tm_year),
                                  str(message_date.tm_mon),
                                  str(message_date.tm_mday))
  message_rel_filename = os.path.join(message_rel_path,
                                      message_file_name)
  message_full_filename = os.path.join(options.local_folder,
                                       message_rel_filename)
  write_eml(message_full_filename, message.as_string().encode())
  sqlcur.execute("""
            INSERT INTO messages (
                     message_filename,
                     message_internaldate) VALUES (?, ?)""",
                    (message_rel_filename,
                     time_for_sqlite))
  message_num = sqlcur.lastrowid
  sqlcur.execute("""
           REPLACE INTO uids (message_num, uid) VALUES (?, ?)""",
                           (message_num, response['id']))
  for label in labels:
    sqlcur.execute("""
       INSERT INTO labels (message_num, label) VALUES (?, ?)""",
                          (message_num, label))

def backup_message(response, saved_uid=None):
  uid = response['id']
  labels = labelIdsToLabels(response.get('labelIds', []))
  timestamp = int(response['internalDate']) / 1000
  try:
    date = time.gmtime(timestamp)
  except OSError as exc:
    # Some platforms report an out-of-range message date as an I/O error.
    raise ValueError('Invalid Gmail internalDate') from exc
  try:
    local_date = datetime.datetime.fromtimestamp(timestamp)
  except (OSError, IOError, OverflowError):
    local_date = datetime.datetime.fromtimestamp(86400)
  relative = os.path.join(str(date.tm_year), str(date.tm_mon),
                          str(date.tm_mday), uid + '.eml')
  encoded = response['raw']
  if isinstance(encoded, str):
    encoded = encoded.encode('ascii')
  raw = base64.b64decode(encoded + b'=' * (-len(encoded) % 4),
                         altchars=b'-_', validate=True)
  if not raw:
    raise ValueError('Empty Gmail message')
  write_eml(os.path.join(options.local_folder, relative), raw)
  # Repair in place to avoid duplicate restore records after corruption.
  old = sqlcur.execute('SELECT message_num FROM uids WHERE uid=?', (uid,)).fetchone()
  if old:
    number = old[0]
    sqlcur.execute('UPDATE messages SET message_filename=?, message_internaldate=? '
                   'WHERE message_num=?', (relative, local_date, number))
    if sqlcur.rowcount == 0:
      # The UID survived but its index row did not. Restore it in place.
      sqlcur.execute('INSERT INTO messages(message_num, message_filename, message_internaldate) '
                     'VALUES (?, ?, ?)', (number, relative, local_date))
    sqlcur.execute('DELETE FROM labels WHERE message_num=?', (number,))
  else:
    sqlcur.execute('INSERT INTO messages(message_filename, message_internaldate) '
                   'VALUES (?, ?)', (relative, local_date))
    number = sqlcur.lastrowid
    sqlcur.execute('INSERT INTO uids(message_num, uid) VALUES (?, ?)', (number, uid))
  sqlcur.executemany('INSERT OR IGNORE INTO labels(message_num,label) VALUES (?,?)',
                     ((number, label) for label in labels))
  sqlcur.execute('INSERT OR REPLACE INTO eml_checksums VALUES (?, ?)',
                 (uid, hashlib.sha256(raw).hexdigest()))
  if saved_uid:
    saved_uid(uid, os.path.join(options.local_folder, relative), old is None)
  return len(raw)


MESSAGE_FAILURE_LABELS = {
  'deleted': '邮件已不存在，已跳过',
  'http_error': 'Gmail 接口返回错误',
  'invalid_response': 'Gmail 返回数据异常',
  'invalid_data': '邮件数据异常，无法保存',
  'database_error': '本地数据库写入失败',
  'processing_error': '邮件处理失败',
  'retry_exhausted': '多次重试仍失败',
}


def _safe_reason(reason):
  text = str(reason or '')
  return text if re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', text) else ''


def _message_failure(uid, code, attempt, details=None, http_status=None, reason=''):
  """Record + log one message failure; never subject/body/credential text."""
  reason = _safe_reason(reason)
  if details is not None:
    details[uid] = (code, http_status, reason, attempt)
  label = MESSAGE_FAILURE_LABELS.get(code, '邮件导出失败')
  extra = ('，HTTP %s' % http_status) if http_status else ''
  if reason:
    extra += '，%s' % reason
  print('邮件 %s… 导出失败：%s%s（第 %d 次尝试），继续处理其余邮件。'
        % (str(uid)[:8], label, extra, attempt), flush=True)
  emit_status({'type': 'message_failure', 'uid': str(uid)[:8], 'code': code,
               'http_status': http_status, 'reason': reason, 'attempt': attempt})


def read_batch(ids, kind, save, failed, progress, details=None, skipped=None):
  """Retry only missing or transiently failed GETs before the next batch."""
  fields = {'backup': 'id,labelIds,internalDate,raw', 'refresh': 'id,labelIds',
            'size': 'id,sizeEstimate'}[kind]
  limiter = get_quota_limiter()
  method = 'gmail.users.messages.get' if kind == 'backup' else 'gmail.users.messages.get.metadata'
  cost = quota_cost(method, profile=limiter.profile)
  work = [(list(ids), 1, 0)] if ids else []
  last_error = {}
  while work:
    pending, attempt, waited = work.pop()
    # A throttle can shrink the window after the size probe or before a
    # retry. Keep the retry count and wait budget for both resulting parts.
    capacity = max(1, limiter.target_limit // cost)
    if len(pending) > capacity:
      work.append((pending[capacity:], attempt, waited))
      pending = pending[:capacity]
    replies = {}
    def collect(uid, response, error):
      replies[uid] = (response, error)

    batch = gmail.new_batch_http_request()
    for uid in pending:
      request = gmail.users().messages().get(
        userId='me', id=uid, format='raw' if kind == 'backup' else 'minimal',
        fields=fields)
      batch.add(request, callback=collect, request_id=uid)
    # Handle whole-batch throttling here too, so the next attempt can be
    # split to fit the reduced target. Only this loop backs off in that case.
    try:
      callGAPI(batch, None, throw_statuses=(429,), throw_reasons=RATE_LIMIT_REASONS)
    except googleapiclient.errors.HttpError as exc:
      replies = {uid: (None, exc) for uid in pending}
    throttled = False
    retry = []
    daily = False
    denied = None
    delay = 0
    saved = excluded_count = 0
    for uid in pending:
      data, error = replies.pop(uid, (None, None))
      if error is None and data and data.get('id') == uid:
        # Keep the commit boundary at the batch, even for the first savepoint.
        # A bad row must not leave a UID that looks complete on the next run.
        if not sqlconn.in_transaction:
          sqlconn.execute('BEGIN')
        sqlconn.execute('SAVEPOINT message_save')
        try:
          labels = data.get('labelIds', [])
          if not isinstance(labels, list) or not all(isinstance(x, str) for x in labels):
            raise ValueError('Invalid Gmail labelIds')
          included = save(data) is not False
        except (ValueError, TypeError, LookupError, AttributeError, OverflowError,
                RuntimeError, sqlite3.IntegrityError, sqlite3.DataError) as exc:
          # Disk, database availability and authentication failures remain fatal.
          sqlconn.execute('ROLLBACK TO message_save')
          failed.add(uid)
          code = ('database_error' if isinstance(exc, (sqlite3.IntegrityError, sqlite3.DataError))
                  else 'processing_error' if isinstance(exc, RuntimeError) else 'invalid_data')
          _message_failure(uid, code, attempt, details, reason=type(exc).__name__)
        else:
          if included:
            saved += 1
          else:
            excluded_count += 1
        sqlconn.execute('RELEASE message_save')
        continue
      decision = 'retry'
      status = reason = None
      if isinstance(error, googleapiclient.errors.HttpError):
        status, reason, _ = http_details(error)
        if status == 404:
          # Listed a moment ago, gone now: retrying cannot bring it back.
          # Tombstone it immediately so a replayed history page or a later
          # full listing neither requests nor reports it again.
          if skipped is not None:
            skipped.add(uid)
          if sqlconn is not None and gyb_history.record_deleted(sqlconn, [uid]):
            _message_failure(uid, 'deleted', attempt, details, 404, reason)
          continue
        decision = retry_decision(status, reason)
        if decision == 'retry':
          throttled |= status == 429 or reason in RATE_LIMIT_REASONS
          delay = max(delay, retry_after(error))
        elif decision == 'daily_limit':
          daily = True
        elif status in (401, 403):
          # googleapiclient has already refreshed and replayed a 401.
          denied = _export_auth_message(error) + (
            '（Invalid credentials 401）' if status == 401 else '（Access denied 403）')
      if decision == 'retry':
        last_error[uid] = (status, reason)
        retry.append(uid)
      elif decision == 'daily_limit' or denied:
        failed.add(uid)
      else:
        failed.add(uid)
        _message_failure(uid, 'http_error' if status else 'invalid_response',
                         attempt, details, status, reason or '')
    limiter.record_result(saved + excluded_count == len(pending), rate_limited=throttled)
    sqlconn.commit()
    progress(saved)
    del batch, replies, data, error
    if daily:
      emit_status({'type': 'quota', 'state': 'daily_limit', 'wait_seconds': 0})
      sys.exit(21)
    if denied:
      if getattr(options, 'require_remembered_login', False) and '[token_expired]' in denied:
        systemErrorExit(23, denied)
      sys.exit(denied)
    if not retry:
      continue
    if attempt == 10 or waited + max(delay, backoff_seconds(attempt, lambda: 1)) > MAX_RETRY_WAIT_SECONDS:
      for uid in retry:
        failed.add(uid)
        status, reason = last_error.get(uid, (None, None))
        _message_failure(uid, 'retry_exhausted', attempt, details, status, reason or '')
      for deferred, tries, _ in work:
        if tries > 1:
          for uid in deferred:
            failed.add(uid)
            status, reason = last_error.get(uid, (None, None))
            _message_failure(uid, 'retry_exhausted', tries, details, status, reason or '')
      emit_status({'type': 'incomplete', 'failed': len(failed)})
      sys.exit(20)
    waited += _backoff(attempt, 10, 'batch failures', minimum=delay)
    work.append((retry, attempt + 1, waited))


def download_messages(ids, kind, failed, committed=None, *, saved_uid=None, excluded=None, details=None, skipped=None):
  if sqlconn is not None:
    gone = gyb_history.tombstoned(sqlconn)
    if gone:
      ids = [uid for uid in ids if uid not in gone]
  limiter = get_quota_limiter()
  method = 'gmail.users.messages.get'
  if kind == 'refresh':
    method += '.metadata'
  cost = quota_cost(method, profile=limiter.profile)
  done = pending_bytes = 0
  def save(data):
    nonlocal pending_bytes
    labels = set(data.get('labelIds', []))
    # Unlike messages.list, history.list has no q or includeSpamTrash filter.
    if excluded is not None and (labels & {'CHAT', 'CHATS'} or
        (not options.spamtrash and labels & {'SPAM', 'TRASH'})):
      excluded.add(data['id'])
      return False
    if kind == 'backup':
      if labels & {'CHAT', 'CHATS'}:
        raise ValueError('Unexpected chat message')
      pending_bytes += backup_message(data, saved_uid)
    elif options.refresh or options.organize_view:
      refresh_message(data)

  def progress(count):
    nonlocal done, pending_bytes
    done += count
    if committed:
      committed(count, pending_bytes)
    pending_bytes = 0
    verb = 'backed up' if kind == 'backup' else 'refreshed'
    rewrite_line('%s %s of %s messages' % (verb, done, len(ids)))

  budget = options.memory_limit * 1024 * 1024 if kind == 'backup' else 0
  start = 0
  while start < len(ids):
    size = max(1, min(options.batch_size, limiter.target_limit // cost))
    chunk = ids[start:start + size]
    start += size
    if not budget or len(chunk) == 1:
      read_batch(chunk, kind, save, failed, progress, details, skipped)
      continue
    # Probe only the next chunk. A single oversized message travels alone.
    sizes = {}
    def remember(data):
      sizes[data['id']] = int(data['sizeEstimate'])
    read_batch(chunk, 'size', remember, failed, lambda n: None, details, skipped)
    group = []
    used = 0
    for uid in chunk:
      if uid not in sizes:
        continue
      if group and used + sizes[uid] > budget:
        read_batch(group, kind, save, failed, progress, details, skipped)
        group = []
        used = 0
      group.append(uid)
      used += sizes[uid]
    if group:
      read_batch(group, kind, save, failed, progress, details, skipped)
  print()


def _backup_plan(settings):
  """Choose a safe cursor and only examine changed or suspect UIDs locally."""
  users = gmail.users()
  # history.list cannot represent arbitrary search expressions. A filtered
  # export must neither consume nor replace a whole-mailbox checkpoint.
  scope = ('spamtrash=%d,refresh=%d' % (options.spamtrash, options.refresh)
           if options.gmail_search == '-is:chat' else None)
  start = settings.get('history_id')
  expired = False
  if (scope and scope == settings.get('history_scope') and gyb_history.valid_id(start)
      and settings.get('history_count') ==
          str(sqlconn.execute('SELECT count(*) FROM sync_active').fetchone()[0])):
    emit_status({'type': 'sync', 'mode': 'incremental', 'added': 0, 'failed': 0})
    changes = gyb_history.read_changes(users, start, callGAPI)
    if changes is not None:
      return (scope, changes, False, *gyb_history.scan_local(sqlconn, options.local_folder, changes))
    expired = True
    print('Gmail 历史记录已过期，改为全量核对。已导出的邮件会保留。')

  # Capture the lower bound BEFORE page one. Changes during listing or
  # downloading may be seen twice, but the next run will not skip them.
  emit_status({'type': 'sync', 'mode': 'full', 'added': 0, 'failed': 0})
  cursor = ''
  if scope:
    profile = callGAPI(users, 'getProfile', userId='me', fields='historyId')
    if isinstance(profile, dict) and gyb_history.valid_id(profile.get('historyId')):
      cursor = profile['historyId']
    else:
      print('未取得有效的 Gmail 历史编号，下次仍将全量核对。')
  changes = gyb_history.Changes(cursor)
  rows = callGAPIpages(users.messages(), 'list', items='messages',
    page_message='Got %%total_items%% Message IDs', maxResults=500,
    userId='me', includeSpamTrash=options.spamtrash, q=options.gmail_search,
    fields='nextPageToken,messages/id')
  candidates = dict.fromkeys(gyb_history.message_id(row) for row in rows)
  if expired:
    # Exact transitions cannot be reconstructed once history expires.
    changes.events.append((cursor, '', 'historyExpired', '[]'))
    for uid, in sqlconn.execute('SELECT uid FROM sync_active'):
      if uid not in candidates:
        changes.events.append((cursor, uid, 'absentFromListing', '[]'))
  return scope, changes, True, candidates, 0, 0


def _backup_mailbox(settings, backup_progress):
  ensure_checksums(sqlconn)
  gyb_history.ensure_tables(sqlconn)
  try:
    scope, changes, full, candidates, already, size = _backup_plan(settings)
  except gyb_history.InvalidHistory as exc:
    systemErrorExit(20, '%s，未更新同步位置，请重新导出。' % exc)
  gyb_history.journal(sqlconn, changes)
  # 404 tombstones are silently dropped from history replays and listings.
  tombstoned = gyb_history.tombstoned(sqlconn)
  if tombstoned:
    candidates = {uid: None for uid in candidates if uid not in tombstoned}
  mode = 'full' if full else 'incremental'
  total = already + len(candidates)
  failed = set()
  failure_details = {}
  gone = set()
  excluded = set()
  files = {}
  to_backup = []
  to_refresh = []
  added = pending_added = downloaded = 0
  print("GYB needs to examine %s messages" % total)
  for uid in candidates:
    if message_is_backed_up(uid, sqlcur, sqlconn, options.local_folder, signatures=files):
      already += 1
      size += files[uid][0]
      # For CLI exports excluding spam/trash we also need current membership
      # when a label change moved a previously archived message in or out.
      # The GUI skips full label refreshes, but the view still needs the
      # current labels of messages Gmail reports as changed. Only the regular
      # backup updates metadata. Offline organization stays read-only.
      if ((options.refresh and full) or
          (uid in changes.touched and (options.refresh or options.organize_view))):
        to_refresh.append(uid)
      elif uid in changes.touched and (not options.spamtrash or not sqlcur.execute(
          'SELECT 1 FROM eml_checksums WHERE uid=?', (uid,)).fetchone()):
        # Older imports (including backup-chat) have no raw digest. Check
        # their current labels before adding them to the active mailbox.
        to_refresh.append(uid)
    else:
      to_backup.append(uid)
  print("GYB already has a backup of %s messages" % already)
  print("GYB needs to backup %s messages" % len(to_backup))

  def saved_uid(uid, path, new):
    nonlocal pending_added
    files[uid] = gyb_history.signature(path)
    pending_added += int(new)

  def committed(count, length, complete=False):
    nonlocal downloaded, size, added, pending_added
    added += pending_added
    pending_added = 0
    downloaded += count
    size += length
    emit_status({'type': 'sync', 'mode': mode, 'added': added, 'failed': len(failed),
                 'total': total - len(excluded) - len(gone), 'already': already, 'downloaded': downloaded})
    if backup_progress:
      backup_progress(total - len(excluded) - len(gone), already + downloaded, size, complete)

  committed(0, 0)
  try:
    download_messages(to_backup, 'backup', failed, committed, saved_uid=saved_uid,
                      excluded=excluded if scope else None,
                      details=failure_details, skipped=gone)
    print("GYB needs to refresh %s messages" % len(to_refresh))
    if to_refresh:
      sqlcur.execute("CREATE TEMP TABLE current_labels (label TEXT)")
      download_messages(to_refresh, 'refresh', failed, excluded=excluded if scope else None,
                        details=failure_details, skipped=gone)
      for uid in excluded.intersection(files):
        already -= 1
        size -= files[uid][0]
  except SystemExit:
    sqlconn.rollback()
    if failed:
      gyb_history.finish(sqlconn, scope, changes, full, files, excluded, failed,
                         failure_details, gone)
      emit_status({'type': 'sync', 'mode': mode, 'added': added, 'failed': len(failed)})
    raise

  gyb_history.finish(sqlconn, scope, changes, full, files, excluded, failed,
                         failure_details, gone)
  emit_status(get_quota_limiter().snapshot('incomplete' if failed else 'complete'))
  if failed:
    print("GYB backup incomplete: %s messages still failed." % len(failed))
    print("失败邮件编号已记录在 msg-db.sqlite 的 backup_failures 表中。")
    committed(0, 0)
    emit_status({'type': 'incomplete', 'failed': len(failed), 'total': total - len(excluded) - len(gone)})
    sys.exit(20)
  committed(0, 0, complete=True)


def _createHttpObj(cache=None, timeout=600):
  # Pass the bundled CA explicitly: httplib2 freezes its default
  # CA_CERTS at import time, and processes that import httplib2 before
  # this module sets HTTPLIB2_CA_CERTS (batch core) would otherwise
  # point at certifi data the frozen exe does not ship.
  http_args = {'cache': cache, 'timeout': timeout,
               'ca_certs': CA_CERTS_PEM if os.path.isfile(CA_CERTS_PEM) else None}
  if os.getenv('GYB_GUI'):
    from gyb_gui_logic import decode_proxy_info
    http_args['proxy_info'] = lambda method: decode_proxy_info(
        httplib2.proxy_info_from_environment(method))
  if 'tls_max_version' in options:
    http_args['tls_maximum_version'] = options.tls_max_version
  if 'tls_min_version' in options:
    http_args['tls_minimum_version'] = options.tls_min_version
  httpc = httplib2.Http(**http_args)
  if os.environ.get('GOOGLE_API_CLIENT_CERTIFICATE') and \
     os.environ.get('GOOGLE_API_CLIENT_PRIVATE_KEY'):
    cert, key, _ = get_cert_files()
    httpc.add_certificate(key, cert, "")
  return httpc

def bytes_to_larger(myval):
  myval = int(myval)
  mysize = 'b'
  if myval > 1024:
    myval = myval / 1024
    mysize = 'kb'
  if myval > 1024:
    myval = myval / 1024
    mysize = 'mb'
  if myval > 1024:
    myval = myval / 1024
    mysize = 'gb'
  if myval > 1024:
    myval = myval / 1024
    mysize = 'tb'
  return '%.2f%s' % (myval, mysize)

def getSizeOfMessages(messages, gmail):
  def _estimate_message(request_id, response, exception):
    nonlocal running_size, message_sizes
    if exception is not None:
      raise exception
    else:
      message_size = int(response['sizeEstimate'])
      message_id = response['id']
      running_size += message_size
      message_sizes[message_id] = message_size

  estimate_count = len(messages)
  estimated_messages = 0
  gbatch = gmail.new_batch_http_request()
  message_sizes = {}
  running_size = 0
  for a_message in messages:
    gbatch.add(gmail.users().messages().get(userId='me',
      id=a_message, format='minimal',
        fields='id,sizeEstimate'),
        callback=_estimate_message)
    estimated_messages += 1
    if len(gbatch._order) == options.batch_size:
      callGAPI(gbatch, None)
      gbatch = gmail.new_batch_http_request()
      rewrite_line("Estimated size %s %s/%s messages" %
        (bytes_to_larger(running_size), estimated_messages,
         estimate_count))
  if len(gbatch._order) > 0:
    callGAPI(gbatch, None)
    rewrite_line("Estimated size %s %s/%s messages" %
      (bytes_to_larger(running_size), estimated_messages,
       estimate_count))
  print('\n')
  return message_sizes

def restore_msg_to_group(gmig, full_message, message_num, sqlconn):
    fstr = BytesIO(full_message)
    media = MediaIoBaseUpload(fstr,
                                                   mimetype='message/rfc822',
                                                   chunksize=-1,
                                                   resumable=True)
    try:
        callGAPI(gmig.archive(), 'insert',
                 groupId=options.email, media_body=media,
                 soft_errors=True)
    except googleapiclient.errors.MediaUploadSizeError as e:
        print('\n ERROR: Message is to large for groups (%smb limit). \
              Skipping...' % max_message_size)
        return
    sqlconn.execute(
         'INSERT OR IGNORE INTO restored_messages (message_num) VALUES (?)',
         (message_num,))
    sqlconn.commit()

def cleanup_from(old_from):
    if not old_from:
        return options.cleanup_from
    parsed_from = list(email.utils.parseaddr(old_from))
    # empty values mean error in parseaddr
    if not parsed_from[0] and not parsed_from[1]:
        return options.cleanup_from
    # no valid email address like:
    # From: Joe Schmo
    # Clean this up to:
    # From: Joe Schmo <gyb-restore@gyb-restore.local
    # so that we don't lose the real name.
    if not parsed_from[1] or parsed_from[1].count('@') != 1:
        parsed_from[1] = 'gyb-restore@gyb-restore.local'
    # Note that parsed_from[0] == None is perfectly acceptable.
    # It means the from header is just an email address.
    # That's what we should land with here also so we don't
    # change it needlessly.
    return email.utils.formataddr(tuple(parsed_from))

def message_hygiene(msg):
    '''Ensure Message-Id, Date and From headers are valid. Replace if not.'''
    omsg = email.message_from_bytes(msg)
    orig_id = omsg['message-id']
    orig_date = omsg['date']
    orig_from = omsg['from']
    gyb_changes = []
    _, orig_id_email = email.utils.parseaddr(orig_id)
    if not orig_id_email:
        new_id = email.utils.make_msgid(domain='gyb-restore.local')
        try:
            omsg.replace_header('Message-ID', new_id)
            omsg.add_header('X-GYB-Orig-Msg-Id', orig_id)
            gyb_changes.append('replaced msgid')
        except KeyError:
            omsg.add_header('Message-ID', new_id)
            gyb_changes.append('added msgid')
    if not orig_date:
        new_date = options.cleanup_date
    else:
        parsed_datetime = email.utils.parsedate_to_datetime(orig_date)
        new_date = email.utils.format_datetime(parsed_datetime)
        # preserve timezone values in parenthesis at end of date header
        # Python doesn't generate these but they seem to be valid and common.
        tz_suffix = re.search(r"(\s\(\w{1,6}\))$", orig_date.strip())
        if tz_suffix:
            new_date += tz_suffix.group(1)
        try:
            new_date_gmt = email.utils.format_datetime(parsed_datetime, usegmt=True)
        except ValueError:
            new_date_gmt = 'not valid gmt'
    if not orig_date or (orig_date != new_date and orig_date != new_date_gmt):
        try:
            omsg.replace_header('Date', new_date)
            omsg.add_header('X-GYB-Orig-Msg-Date', orig_date)
            gyb_changes.append('replaced date')
        except KeyError:
            omsg.add_header('Date', new_date)
            gyb_changes.append('added date')
    new_from = cleanup_from(orig_from)
    if orig_from != new_from:
        try:
            omsg.replace_header('From', new_from)
            omsg.add_header('X-GYB-Orig-Msg-From', orig_from)
            gyb_changes.append('replaced from')
        except KeyError:
            omsg.add_header('From', new_from)
            gyb_changes.append('added from')
    if gyb_changes:
        omsg.add_header('X-GYB-Changes', ', '.join(gyb_changes))
        omsg.add_header('X-GYB-Changes-Made', email.utils.formatdate(localtime=True))
    return omsg.as_bytes()


def adapt_date_iso(val):
    """Adapt datetime.date to ISO 8601 date."""
    return val.isoformat()

def adapt_datetime_iso(val):
    """Adapt datetime.datetime to timezone-naive ISO 8601 date."""
    return val.isoformat()

def adapt_datetime_epoch(val):
    """Adapt datetime.datetime to Unix timestamp."""
    # yuck, we aren't actually storing timestamps in the GYB database.
    #return int(val.timestamp())
    return str(val)

def convert_date(val):
    """Convert ISO 8601 date to datetime.date object."""
    return datetime.date.fromisoformat(val.decode())

def convert_datetime(val):
    """Convert ISO 8601 datetime to datetime.datetime object."""
    return datetime.datetime.fromisoformat(val.decode())

def convert_timestamp(val):
    """Convert Unix epoch timestamp to datetime.datetime object."""
    # yuck, we aren't actually storing timestamps in the GYB
    # database. I blame the original developer :-)
    # return datetime.datetime.fromtimestamp(int(val))
    my_date = val.decode('UTF-8')
    date_format = '%Y-%m-%d %H:%M:%S'
    try:
        return datetime.datetime.strptime(my_date, date_format)
    except ValueError as v:
        ulr = len(v.args[0].partition('unconverted data remains: ')[2])
        if ulr:
            my_date = datetime.datetime.strptime(my_date[:-ulr], date_format)
        else:
            raise v

def main(argv, *, backup_service=None, backup_progress=None, backup_status=None):
  global options, _quota_limiter, _backup_status, allLabelIds
  configure_utf8_stdio()
  options = SetupOptionParser(argv)
  _quota_limiter = None
  with ExitStack() as locks:
    if options.action in ('count', 'backup') and options.email and not (
        options.version or options.shortversion):
      locks.enter_context(export_lock('mail:' + options.email.strip().casefold()))
      if options.action == 'backup':
        folder = options.local_folder
        if folder == 'XXXuse-email-addressXXX':
          folder = 'GYB-GMail-Backup-' + options.email
        locks.enter_context(directory_lock(folder))
    try:
      if options.action != 'backup':
        return run_action()
      allLabelIds = {}
      _backup_status = backup_status
      return run_action(backup_service, backup_progress)
    except LoginRequiredError as exc:
      print(str(exc), flush=True)
      sys.exit(23)
    except LoginRefreshError as exc:
      detail = '（%s）' % exc.reason if exc.reason else ''
      if '重新授权' in exc.reason or '重新验证' in exc.reason:
        systemErrorExit(4, '[login_refresh] 暂时无法刷新登录%s。' % detail)
      systemErrorExit(4, '[login_refresh] 暂时无法刷新登录%s，'
                         '请检查网络和代理能否访问 oauth2.googleapis.com 后重试。' % detail)
    except LoginStorageError:
      systemErrorExit(24, '[login_storage] 无法加密保存登录，请检查 Windows 账号和配置目录权限。')
    except google.auth.exceptions.RefreshError as exc:
      # Initial credential refresh happens before the API retry loop. Keep
      # its previous process exit code, but never print the exception body.
      _exit_export_auth_error(exc, 1)
      if os.getenv('GYB_GUI'):
        systemErrorExit(1, 'Google 授权未完成，请在「账号与授权」页重试。')
      raise
    except googleapiclient.errors.HttpError as exc:
      if exc.resp.status in (401, 403):
        _exit_export_auth_error(exc, 1)
      if os.getenv('GYB_GUI'):
        systemErrorExit(1, 'Google API 请求失败，HTTP %d' % exc.resp.status)
      raise
    except Exception as exc:
      # Transport and OAuth exceptions can include proxy credentials,
      # callback URLs or token responses. Do not forward them to the GUI.
      if os.getenv('GYB_GUI') and backup_service is None:
        if isinstance(exc, (google.auth.exceptions.TransportError, httplib2.HttpLib2Error,
                            ConnectionError, TimeoutError, socket.gaierror, ssl.SSLError)):
          systemErrorExit(4, '网络连接失败，请检查代理设置。')
        systemErrorExit(1, '操作未完成（%s）。' % type(exc).__name__)
      raise
    finally:
      _backup_status = None
      # Closing rolls back only uncommitted rows. A later run can replace
      # an orphan EML left after an interruption between replace and commit.
      if options.action == 'backup' and globals().get('sqlconn') is not None:
        sqlconn.close()


def run_action(backup_service=None, backup_progress=None):
  global gmail
  if options.debug:
    httplib2.debuglevel = 4

  if options.action == 'authorize-operator':
    # Signing in is independent of any delegated mailbox or Gmail access.
    if not remember.supported():
      raise LoginStorageError
    getCloudCredentials(None, renewable=True, local_server=True,
                        remember_dir=options.config_folder,
                        service_account=options.impersonate_service_account)
    return
  if backup_service is None and not os.getenv('GYB_GUI'):
    doGYBCheckForUpdates(debug=options.debug)
  if options.version:
    print(getGYBVersion())
    print('Path: %s' % getProgPath())
    print('ConfigPath: %s' % options.config_folder)
    print(ssl.OPENSSL_VERSION)
    anonhttpc = _createHttpObj()
    headers = {'User-Agent': getGYBVersion(' | ')}
    if os.environ.get('GOOGLE_API_CLIENT_CERTIFICATE') and \
     os.environ.get('GOOGLE_API_CLIENT_PRIVATE_KEY'):
      host = 'gmail.mtls.googleapis.com'
    else:
      host = 'gmail.googleapis.com'
    anonhttpc.request(f'https://{host}', headers=headers)
    cipher_name, tls_ver, _ = anonhttpc.connections[f'https:{host}'].sock.cipher()
    print(f'{host} connects using {tls_ver} {cipher_name}')
    sys.exit(0)
  if options.shortversion:
    sys.stdout.write(__version__)
    sys.exit(0)
  if options.action == 'split-mbox':
    print('split-mbox is no longer necessary and is deprecated. Mbox file size should not impact restore performance in this version.')
    sys.exit(1)
  if not options.email:
    print('ERROR: --email is required.')
    sys.exit(1)
  if options.action in ['restore', 'restore-group', 'restore-mbox'] and \
     options.gmail_search != '-is:chat':
    print('ERROR: --search does not work with restores.')
    sys.exit(1)
  if options.local_folder == 'XXXuse-email-addressXXX':
    options.local_folder = "GYB-GMail-Backup-%s" % options.email
  if options.action == 'create-project':
    doCreateProject()
    sys.exit(0)
  elif options.action == 'delete-projects':
    doDelProjects()
    sys.exit(0)
  elif options.action == 'check-service-account':
    doCheckServiceAccount()
    sys.exit(0)
  if options.extra_reserved_labels:
    global reserved_labels
    reserved_labels = reserved_labels + options.extra_reserved_labels
  if options.extra_system_labels:
    global system_labels
    system_labels = system_labels + options.extra_system_labels
  if backup_service is not None:
    gmail = backup_service
  elif not options.service_account:  # 3-Legged OAuth
    getValidOauth2TxtCredentials()
    if not doesTokenMatchEmail():
      sys.exit(9)
    gmail = buildGAPIObject('gmail')
  else:
    gmail = buildGAPIServiceObject('gmail')
  if not os.path.isdir(options.local_folder):
    if options.action in ['backup', 'backup-chat']:
      os.mkdir(options.local_folder)
    elif options.action in ['restore', 'restore-group', 'restore-mbox']:
      print('ERROR: Folder %s does not exist. Cannot restore.'
        % options.local_folder)
      sys.exit(3)

  sqldbfile = os.path.join(options.local_folder, 'msg-db.sqlite')
  # Do we need to initialize a new database?
  newDB = not os.path.isfile(sqldbfile)
  
  # If we're not doing a estimate or if the db file actually exists we open it
  # (creates db if it doesn't exist)
  if options.action not in ['count', 'purge', 'purge-labels', 'print-labels',
    'quota', 'revoke', 'create-label']:
    if options.action not in ['estimate', 'restore-mbox', 'restore-group'] or os.path.isfile(sqldbfile):
      print("\nUsing backup folder %s" % options.local_folder)
      global sqlconn
      global sqlcur
      sqlite3.register_adapter(datetime.date, adapt_date_iso)
      sqlite3.register_adapter(datetime.datetime, adapt_datetime_iso)
      sqlite3.register_adapter(datetime.datetime, adapt_datetime_epoch)
      sqlite3.register_converter("date", convert_date)
      sqlite3.register_converter("datetime", convert_datetime)
      sqlite3.register_converter("timestamp", convert_timestamp)
      sqlconn = sqlite3.connect(sqldbfile,
        detect_types=sqlite3.PARSE_DECLTYPES)
      sqlcur = sqlconn.cursor()
      if not newDB and options.action == 'backup':
        newDB = _uninitialized_backup_db(sqlconn)
      if newDB:
        initializeDB(sqlconn, options.email)
      db_settings = get_db_settings(sqlcur)
      check_db_settings(db_settings, options.action, options.email)
      if options.action not in ['restore', 'restore-group', 'restore-mbox']:
        if db_settings['db_version'] <  __db_schema_version__:
          convertDB(sqlconn, db_settings['db_version'])
          db_settings = get_db_settings(sqlcur)
        if options.action == 'reindex':
          getMessageIDs(sqlconn, options.local_folder)
          rebuildUIDTable(sqlconn)
          sqlconn.commit()
          sys.exit(0)
    else:
      sqlconn = sqlite3.connect(':memory:')
      sqlcur = sqlconn.cursor()

  # BACKUP #
  if options.action == 'backup':
    if options.batch_size == 0:
      options.batch_size = 10
    _backup_mailbox(db_settings, backup_progress)
    if getattr(options, 'organize_view', None):
      # Derived readable view; failures here must not fail the backup.
      try:
        sqlconn.commit()
        import gyb_organize
        counts = gyb_organize.organize_mailbox(
            options.local_folder, options.organize_view, options.email)
        print(gyb_organize.summary_text(counts), flush=True)
        if counts['copied'] or counts['missing']:
          emit_status({'type': 'organize', 'ok': True, 'copied': counts['copied'],
                       'missing': counts['missing']})
      except Exception as exc:
        print('整理视图更新失败（原始备份不受影响），请手动整理查看详情。%s' % type(exc).__name__,
              flush=True)
        emit_status({'type': 'organize', 'ok': False, 'copied': 0, 'missing': 0})

  # BACKUP-CHAT
  elif options.action == 'backup-chat':
    if options.batch_size == 0:
      options.batch_size = 10
    if options.gmail_search == '-is:chat':
      options.gmail_search = 'is:chat'
    page_message = 'Got %%total_items%% Chat IDs'
    messages_to_process = callGAPIpages(gmail.users().messages(),
      'list', items='messages', page_message=page_message, maxResults=500,
      userId='me', includeSpamTrash=options.spamtrash, q=options.gmail_search,
      fields='nextPageToken,messages/id')
    backup_path = options.local_folder
    if not os.path.isdir(backup_path):
      os.mkdir(backup_path)
    messages_to_backup = []
    # Determine which messages from the search we haven't processed before.
    print("GYB needs to examine %s Chats" % len(messages_to_process))
    for message_num in messages_to_process:
      if newDB or not message_is_backed_up(message_num['id'], sqlcur, sqlconn,
              options.local_folder):
        messages_to_backup.append(message_num['id'])
    print("GYB already has a backup of %s Chats" %
      (len(messages_to_process) - len(messages_to_backup)))
    backup_count = len(messages_to_backup)
    print("GYB needs to backup %s Chats" % backup_count)
    if options.memory_limit:
      memory_limit = options.memory_limit * 1024 * 1024
      message_sizes = getSizeOfMessages(messages_to_backup, gmail)
      request_size = 0
    backed_up_messages = 0
    gbatch = gmail.new_batch_http_request()
    for a_message in messages_to_backup:
      if options.memory_limit:
        request_size += message_sizes[a_message]
      if len(gbatch._order) == options.batch_size or (options.memory_limit and request_size >= memory_limit):
        callGAPI(gbatch, None, soft_errors=True)
        gbatch = gmail.new_batch_http_request()
        sqlconn.commit()
        if options.memory_limit:
          request_size = message_sizes[a_message]
        rewrite_line("backed up %s of %s Chats" %
          (backed_up_messages, backup_count))
      gbatch.add(gmail.users().messages().get(userId='me',
        id=a_message, format='full',
        fields='id,threadId,internalDate,labelIds,payload'),
        callback=backup_chat)
      backed_up_messages += 1
    if len(gbatch._order) > 0:
      callGAPI(gbatch, None, soft_errors=True)
      sqlconn.commit()
      rewrite_line("backed up %s of %s messages" %
        (backed_up_messages, backup_count))
    print("\n")

  # RESTORE #
  elif options.action == 'restore':
    if options.batch_size == 0:
      options.batch_size = 1
    resumedb = os.path.join(options.local_folder, 
                            "%s-restored.sqlite" % options.email)
    if options.noresume:
      try:
        os.remove(resumedb)
      except OSError:
        pass
      except IOError:
        pass
    sqlcur.execute('ATTACH ? as resume', (resumedb,))
    sqlcur.executescript('''CREATE TABLE IF NOT EXISTS resume.restored_messages 
                        (message_num INTEGER PRIMARY KEY); 
                        CREATE TEMP TABLE skip_messages (message_num INTEGER \
                          PRIMARY KEY);''')
    sqlcur.execute('''INSERT INTO skip_messages SELECT message_num from \
      restored_messages''')
    sqlcur.execute('''SELECT message_num, message_internaldate, \
      message_filename FROM messages
                      WHERE message_num NOT IN skip_messages ORDER BY \
                      message_internaldate DESC''') # All messages

    messages_to_restore_results = sqlcur.fetchall()
    restore_count = len(messages_to_restore_results)
    current = 0
    gbatch = gmail.new_batch_http_request()
    max_batch_bytes = 8 * 1024 * 1024
    current_batch_bytes = 5000 # accounts for metadata
    largest_in_batch = 0
    for x in messages_to_restore_results:
      current += 1
      message_filename = x[2]
      message_num = x[0]
      if not os.path.isfile(os.path.join(options.local_folder,
        message_filename)):
        print('WARNING! file %s does not exist for message %s'
          % (os.path.join(options.local_folder, message_filename),
            message_num))
        print('  this message will be skipped.')
        continue
      with open(os.path.join(options.local_folder, message_filename), 'rb') as f:
          full_message = f.read()
      if options.cleanup:
          full_message = message_hygiene(full_message)
      labels = []
      if not options.strip_labels:
        sqlcur.execute('SELECT DISTINCT label FROM labels WHERE message_num \
          = ?', (message_num,))
        labels_results = sqlcur.fetchall()
        for l in labels_results:
          if options.label_prefix:
            if l[0].lower() != 'unread':
              labels.append(options.label_prefix[0] + "/" + l[0])
            else:
              labels.append(l[0])
          else:
            if l == ('CHAT',):
              l = ('Chats_restored',)
            labels.append(l[0])
      if options.label_restored:
        for restore_label in options.label_restored:
          labels.append(restore_label)
      labelIds = labelsToLabelIds(labels)
      body = {'labelIds': labelIds}
      b64_message_size = (len(full_message)/3) * 4
      if b64_message_size > 1 * 1024 * 1024 or options.batch_size == 1:
        # don't batch/raw >1mb messages, just do single
        rewrite_line('restoring %s message (%s/%s)' %
          (humansize(b64_message_size), current, restore_count))
        fstr = BytesIO(full_message)
        media = googleapiclient.http.MediaIoBaseUpload(fstr,
                                                       mimetype='message/rfc822',
                                                       chunksize=-1,
                                                       resumable=True)
        try:
          response = callGAPI(gmail.users().messages(), 'import_',
            userId='me', throw_reasons=['invalidArgument',], media_body=media, body=body,
            deleted=options.vault, soft_errors=True, neverMarkSpam=True)
          exception = None
        except (googleapiclient.errors.HttpError, googleapiclient.errors.MediaUploadSizeError) as e:
          response = None
          exception = e
        restored_message(request_id=str(message_num), response=response,
          exception=exception)
        rewrite_line('restored single large message (%s/%s)' % (current,
          restore_count))
        continue
      if b64_message_size > largest_in_batch:
        largest_in_batch = b64_message_size
      raw_message = base64.urlsafe_b64encode(full_message).decode('utf-8')
      body['raw'] = raw_message
      current_batch_bytes += len(raw_message)
      for labelId in labelIds:
        current_batch_bytes += len(labelId)
      if len(gbatch._order) > 0 and current_batch_bytes > max_batch_bytes:
        # this message would put us over max, execute current batch first
        rewrite_line("restoring %s messages (%s/%s)" % (len(gbatch._order),
          current, restore_count))
        callGAPI(gbatch, None, soft_errors=True)
        gbatch = gmail.new_batch_http_request()
        sqlconn.commit()
        current_batch_bytes = 5000
        largest_in_batch = 0
      gbatch.add(gmail.users().messages().import_(userId='me',
        body=body, fields='id', deleted=options.vault,
        neverMarkSpam=True), callback=restored_message,
          request_id=str(message_num))
      if len(gbatch._order) == options.batch_size:
        rewrite_line("restoring %s messages (%s/%s)" % (len(gbatch._order),
          current, restore_count))
        callGAPI(gbatch, None, soft_errors=True)
        gbatch = gmail.new_batch_http_request()
        sqlconn.commit()
        current_batch_bytes = 5000
        largest_in_batch = 0
    if len(gbatch._order) > 0:
      rewrite_line("restoring %s messages (%s/%s)" % (len(gbatch._order),
        current, restore_count))
      callGAPI(gbatch, None, soft_errors=True)
      sqlconn.commit()
    print("\n")
    sqlconn.commit()
    sqlconn.execute('DETACH resume')
    sqlconn.commit()

 # RESTORE-MBOX #
  elif options.action == 'restore-mbox':
    if options.batch_size == 0:
      options.batch_size = 1
    resumedb = os.path.join(options.local_folder,
                            "%s-restored.sqlite" % options.email)
    if options.noresume:
      try:
        os.remove(resumedb)
      except OSError:
        pass
      except IOError:
        pass
    sqlcur.execute('ATTACH ? as mbox_resume', (resumedb,))
    sqlcur.executescript('''CREATE TABLE
                        IF NOT EXISTS mbox_resume.restored_messages
                        (message_num TEXT PRIMARY KEY)''')
    sqlcur.execute('SELECT message_num FROM mbox_resume.restored_messages')
    messages_to_skip_results = sqlcur.fetchall()
    messages_to_skip = []
    for a_message in messages_to_skip_results:
      messages_to_skip.append(a_message[0])
    current_batch_bytes = 5000
    gbatch = gmail.new_batch_http_request()
    max_batch_bytes = 8 * 1024 * 1024
    # Look for Google Vault XML and CSV metadata which contains message labels map
    vault_label_map = {}
    vault_csv_label_map = {}
    if not options.strip_labels:
      for path, subdirs, files in os.walk(options.local_folder):
        for filename in files:
          file_suffix = filename[-4:].lower()
          if file_suffix not in ['.xml', '.csv']:
            continue
          file_path = os.path.join(path, filename)
          print("\nReading Vault labels from %s file %s" % (humansize(file_path), file_path))
          print("large files may take some time to read...")
          if file_suffix == '.xml':
              for _, elem in etree.iterparse(file_path, events=('end',)):
                  if elem.tag == 'Document':
                      labels = ''
                      fileid = None
                      for tag in elem.iter('Tag'):
                          if tag.attrib['TagName'] == 'Labels':
                              labels = tag.attrib.get('TagValue', '')
                      for file in elem.iter('ExternalFile'):
                          fileid = file.attrib.get('FileName', None)
                      if fileid and labels:
                          vault_label_map[fileid] = labels
                  elem.clear()  # keep memory usage down on very large files
          elif file_suffix == '.csv':
              with open(file_path, 'r') as f:
                  csv_data = DictReader(f)
                  for row in csv_data:
                      msg_id = row.get('Rfc822MessageId')
                      if msg_id:
                          vault_csv_label_map[msg_id] = row.get('Labels', '')
    # Look for and restore mbox files
    for path, subdirs, files in os.walk(options.local_folder):
      for filename in files:
        file_extension = filename.split('.')[-1]
        if file_extension not in mbox_extensions:
          continue
        file_path = os.path.join(path, filename)
        print("\nRestoring from %s file %s..." % (humansize(file_path), file_path))
        mbox = fmbox.fmbox(file_path)
        current = 0
        while True:
          current += 1
          message_marker = '%s-%s' % (file_path, current)
          # shorten request_id to prevent content-id errors
          request_id = hashlib.md5(message_marker.encode('utf-8')).hexdigest()[:25]
          if request_id in messages_to_skip:
            rewrite_line(' skipping already restored message #%s' % (current,))
            try:
              mbox.skip()
            except StopIteration:
              break
            continue
          try:
            message = mbox.next()
          except StopIteration:
            break
          mbox_pct = percentage(mbox._mbox_position, mbox._mbox_size)
          deleted = options.vault
          labels = options.label_restored.copy()
          if not options.strip_labels:
            if vault_label_map:
              mbox_from = message.get_from()
              mbox_fileid = mbox_from.split('@')[0]
              labels_str = vault_label_map.get(mbox_fileid, '')
            elif vault_csv_label_map:
                # message id (minus < and >)
                msg_id = message.get_header(b'message-id', case_insensitive=True)[1:-2]
                labels_str = vault_csv_label_map.get(msg_id, '')
            else:
              labels_str = message.get_header(b'X-Gmail-Labels')
            mybytes, encoding = email.header.decode_header(labels_str)[0]
            if encoding != None:
              try:
                labels_str = mybytes.decode(encoding)
              except UnicodeDecodeError:
                pass
            labels.extend([p.strip(string.whitespace+'\"') for p in re.split("(,|\\\".*?\\\"|'.*?')", labels_str) if p.strip(',')])
          cased_labels = []
          for label in labels:
            if label == '' or label == None:
              labels.remove(label)
              continue
            label = label.strip()
            if label == '^OPENED':
              labels.remove(label)
              continue
            elif label == '^DELETED':
              deleted = True
              labels.remove(label)
              continue
            elif label[0] == '^':
              label = label[1:]
            if label.lower() in reserved_labels:
              label = label.upper()
              if label in ['CHAT', 'CHATS']:
                cased_labels.append('Chats_restored')
                continue
              if label == 'DRAFTS':
                label = 'DRAFT' 
              cased_labels.append(label)
            else:
              cased_labels.append(label)
          labelIds = labelsToLabelIds(cased_labels)
          rewrite_line(" message %s - %s%%" % (current, mbox_pct))
          full_message = message.as_bytes()
          if options.cleanup:
              full_message = message_hygiene(full_message)
          body = {}
          if labelIds:
            body['labelIds'] = labelIds
          b64_message_size = (len(full_message)/3) * 4
          rewrite_line(" reading message %s... - %s%%" % (current, mbox_pct))
          if b64_message_size > 1 * 1024 * 1024:
            # don't batch/raw >1mb messages, just do single
            rewrite_line(" restoring %s message %s - %s%%" % (humansize(b64_message_size),current,mbox_pct))
            fstr = BytesIO(full_message)
            media = googleapiclient.http.MediaIoBaseUpload(fstr,
                                                           mimetype='message/rfc822',
                                                           chunksize=-1,
                                                           resumable=True)
            try:
              response = callGAPI(gmail.users().messages(), 'import_',
                userId='me', throw_reasons=['invalidArgument',], media_body=media, body=body,
                deleted=deleted, soft_errors=True, neverMarkSpam=True)
              if response == None:
                continue
              exception = None
            except (googleapiclient.errors.HttpError, googleapiclient.errors.MediaUploadSizeError) as e:
              response = None
              exception = e
            restored_message(request_id=request_id, response=response,
              exception=exception)
            rewrite_line(" restored single large message (%s)" % (current,))
            continue
          raw_message = base64.urlsafe_b64encode(full_message).decode('utf-8')
          body['raw'] = raw_message
          current_batch_bytes += len(raw_message)
          if len(gbatch._order) > 0 and current_batch_bytes > max_batch_bytes:
            # this message would put us over max, execute current batch first
            rewrite_line(" restoring %s messages %s - %s%%" % (len(gbatch._order), current, mbox_pct))
            callGAPI(gbatch, None, soft_errors=True)
            gbatch = gmail.new_batch_http_request()
            sqlconn.commit()
            current_batch_bytes = 5000
            largest_in_batch = 0
          gbatch.add(gmail.users().messages().import_(userId='me',
            body=body, fields='id',
            deleted=deleted, neverMarkSpam=True),
            callback=restored_message,
            request_id=request_id)
          if len(gbatch._order) == options.batch_size:
            rewrite_line(" restoring %s messages (%s) - %s%%" % (len(gbatch._order), current, mbox_pct))
            callGAPI(gbatch, None, soft_errors=True)
            gbatch = gmail.new_batch_http_request()
            sqlconn.commit()
            current_batch_bytes = 5000
            largest_in_batch = 0
        if len(gbatch._order) > 0:
          rewrite_line( "restoring %s messages (%s)" % (len(gbatch._order), current,))
          callGAPI(gbatch, None, soft_errors=True)
          sqlconn.commit()
    print('\ndone!')
    sqlconn.commit()
    sqlconn.execute('DETACH mbox_resume')
    sqlconn.commit()

  # RESTORE-GROUP #
  elif options.action == 'restore-group':
    if not options.service_account:  # 3-Legged OAuth
      gmig = buildGAPIObject('groupsmigration')
    else:
      gmig = buildGAPIServiceObject('groupsmigration')
    max_message_size = gmig._rootDesc['resources']['archive']['methods']['insert']['mediaUpload']['maxSize']
    print('Groups supports restore of messages up to %s' % max_message_size)
    resumedb = os.path.join(options.local_folder,
                            "%s-restored.sqlite" % options.email)
    if options.noresume:
      try:
        os.remove(resumedb)
      except OSError:
        pass
      except IOError:
        pass
    # if msg-db.sqlite exists assume this is a GYB format folder
    # otherwise look for mbox files
    gyb_format = os.path.isfile(os.path.join(options.local_folder, 'msg-db.sqlite'))
    if gyb_format:
      sqlcur.execute('ATTACH ? as resume', (resumedb,))
      sqlcur.executescript('''CREATE TABLE IF NOT EXISTS resume.restored_messages
                        (message_num INTEGER PRIMARY KEY);
          CREATE TEMP TABLE skip_messages (message_num INTEGER PRIMARY KEY);''')
      sqlcur.execute('''INSERT INTO skip_messages SELECT message_num
        FROM restored_messages''')
      sqlcur.execute('''SELECT message_num, message_internaldate,
        message_filename FROM messages
            WHERE message_num NOT IN skip_messages
              ORDER BY message_internaldate DESC''')
      messages_to_restore_results = sqlcur.fetchall()
      restore_count = len(messages_to_restore_results)
      current = 0
      for x in messages_to_restore_results:
        current += 1
        rewrite_line("restoring message %s of %s from %s" %
          (current, restore_count, x[1]))
        message_num = x[0]
        message_filename = x[2]
        if not os.path.isfile(os.path.join(options.local_folder,
          message_filename)):
          print('WARNING! file %s does not exist for message %s' %
            (os.path.join(options.local_folder, message_filename), message_num))
          print('  this message will be skipped.')
          continue
        with open(os.path.join(options.local_folder, message_filename), 'rb') as f:
            full_message = f.read()
        if options.cleanup:
            full_message = message_hygiene(full_message)
        restore_msg_to_group(gmig, full_message, message_num, sqlconn)
    else: # mbox format
        sqlcur.execute('ATTACH ? as resume', (resumedb,))
        sqlcur.executescript('''CREATE TABLE
                            IF NOT EXISTS resume.restored_messages
                            (message_num TEXT PRIMARY KEY)''')
        sqlcur.execute('SELECT message_num FROM resume.restored_messages')
        messages_to_skip_results = sqlcur.fetchall()
        messages_to_skip = []
        for a_message in messages_to_skip_results:
          messages_to_skip.append(a_message[0])
            # Look for and restore mbox files
        for path, subdirs, files in os.walk(options.local_folder):
          for filename in files:
            file_extension = filename.split('.')[-1]
            if file_extension not in mbox_extensions:
              continue
            file_path = os.path.join(path, filename)
            print("\nRestoring from %s file %s..." % (humansize(file_path), file_path))
            mbox = fmbox.fmbox(file_path)
            current = 0
            while True:
              current += 1
              message_marker = '%s-%s' % (file_path, current)
              # shorten request_id to prevent content-id errors
              request_id = hashlib.md5(message_marker.encode('utf-8')).hexdigest()[:25]
              if request_id in messages_to_skip:
                rewrite_line(' skipping already restored message #%s' % (current,))
                try:
                  mbox.skip()
                except StopIteration:
                  break
                continue
              try:
                message = mbox.next()
              except StopIteration:
                break
              mbox_pct = percentage(mbox._mbox_position, mbox._mbox_size)
              rewrite_line(" message %s - %s%%" % (current, mbox_pct))
              full_message = message.as_bytes()
              if options.cleanup:
                  full_message = message_hygiene(full_message)
              restore_msg_to_group(gmig, full_message, request_id, sqlconn)
    sqlconn.commit()
    sqlconn.execute('DETACH resume')
    sqlconn.commit()

  # COUNT 
  elif options.action == 'count':
    if options.batch_size == 0:
      options.batch_size = 10
    messages_to_process = callGAPIpages(gmail.users().messages(),
      'list', items='messages', maxResults=500,
      userId='me', includeSpamTrash=options.spamtrash, q=options.gmail_search,
      fields='nextPageToken,messages/id')
    estimate_count = len(messages_to_process)
    get_quota_limiter()._maybe_emit(force=True)
    print("%s,%s" % (options.email, estimate_count))

  # PURGE #
  elif options.action == 'purge':
    if options.batch_size == 0:
      options.batch_size = 1000
    page_message = 'Got %%total_items%% Message IDs'
    messages_to_process = callGAPIpages(gmail.users().messages(),
      'list', items='messages', page_message=page_message,
      userId='me', includeSpamTrash=True, q=options.gmail_search,
      maxResults=500, fields='nextPageToken,messages/id')
    purge_count = len(messages_to_process)
    purged_messages = 0
    i = 0
    purge_chunks = [[]]
    for a_message in messages_to_process:
      purge_chunks[i].append(a_message['id'])
      if len(purge_chunks[i]) == options.batch_size:
        i += 1
        purge_chunks.append([])
      purged_messages += 1
    n = 0
    for purge_chunk in purge_chunks:
      if purge_chunk: # make sure we actually have some IDs
        n = n + len(purge_chunk)
        callGAPI(gmail.users().messages(), function='batchDelete',
          userId='me', body={'ids': purge_chunk})
        rewrite_line("purged %s of %s messages" % (n, purge_count))
    print("\n")

  # PURGE-LABELS #
  elif options.action == 'purge-labels':
    pattern = options.gmail_search
    safe_chars = "-_.() %s%s" % (string.ascii_letters, string.digits)
    if pattern == '-is:chat':
      pattern = '.*'
    pattern = re.compile(pattern)
    existing_labels = callGAPI(gmail.users().labels(), 'list',
      userId='me', fields='labels(id,name,type)')
    for label_result in existing_labels['labels']:
      if label_result['type'] == 'system' or not \
        pattern.search(label_result['name']):
        continue
      try:
        rewrite_line('Deleting label %s' % label_result['name'])
      except UnicodeEncodeError:
        printable_name = ''.join(c for c in label_result['name'] if c in safe_chars)
        rewrite_line('Deleting label %s' % printable_name)
      callGAPI(gmail.users().labels(), 'delete',
        userId='me', id=label_result['id'], soft_errors=True)
    print('\n')

  # PRINT-LABELS #
  elif options.action == 'print-labels':
    safe_chars = "-_.() %s%s" % (string.ascii_letters, string.digits)
    labels = callGAPI(gmail.users().labels(), 'list',
                               userId='me', fields='labels(id,name,type)')
    all_system_labels = [label for label in labels.get('labels') if label['type'] == 'system']
    all_user_labels = [label for label in labels.get('labels') if label['type'] != 'system']
    all_system_labels = sorted(all_system_labels, key = lambda i: i['name'])
    all_user_labels = sorted(all_user_labels, key = lambda i: i['name'])
    for label_list in [all_system_labels, all_user_labels]:
      for label in label_list:
        try:
          print('%s (%s)' % (label['name'], label['id']))
        except UnicodeEncodeError:
          printable_name = ''.join(c for c in label['name'] if c in safe_chars)
          print('%s: (%s)' % (printable_name, label['id']))
    print('\n')

  # QUOTA #
  elif options.action == 'quota':
    if not options.service_account:  # 3-Legged OAuth
      drive = buildGAPIObject('drive')
    else:
      drive = buildGAPIServiceObject('drive')
    quota_results = callGAPI(drive.about(), 'get',
      fields='quotaBytesTotal,quotaBytesUsedInTrash,quotaBytesUsedAggregate,qu\
otaBytesByService,quotaType')
    for key in quota_results:
      if key == 'quotaBytesByService':
        print('Service Usage:')
        for service in quota_results[key]:
          myval = int(service['bytesUsed'])
          myval = bytes_to_larger(myval)
          service_name = '%s%s' % (service['serviceName'][0],
            service['serviceName'][1:].lower())
          print(' %s: %s' % (service_name, myval))
        continue
      myval = quota_results[key]
      mysize = ''
      if myval.isdigit():
        myval = bytes_to_larger(myval)
      print('%s: %s' % (key, myval))

  # REVOKE
  elif options.action == 'revoke':
    if options.service_account:
      print('ERROR: --action revoke does not work with --service-account')
      sys.exit(5)
    auth_as = options.use_admin if options.use_admin else options.email
    oauth2file = os.path.join(options.config_folder, '%s.cfg' % auth_as)
    credentials = getOauth2TxtStorageCredentials()
    if credentials is None:
      return
    simplehttp = _createHttpObj()
    params = {'token': credentials.refresh_token}
    revoke_uri = 'https://accounts.google.com/o/oauth2/revoke?%s' % urlencode(params)
    sys.stdout.write('This authorizaton token will self-destruct in 3...')
    sys.stdout.flush()
    time.sleep(1)
    sys.stdout.write('2...')
    sys.stdout.flush()
    time.sleep(1)
    sys.stdout.write('1...')
    sys.stdout.flush()
    time.sleep(1)
    sys.stdout.write('boom!\n')
    sys.stdout.flush()
    simplehttp.request(revoke_uri, 'GET')
    os.remove(oauth2file)

  # ESTIMATE #
  elif options.action == 'estimate':
    if options.batch_size == 0:
      options.batch_size = 10
    page_message = 'Got %%total_items%% Message IDs'
    messages_to_process = callGAPIpages(gmail.users().messages(),
      'list', items='messages', page_message=page_message,
      userId='me', includeSpamTrash=options.spamtrash, q=options.gmail_search,
      maxResults=500, fields='nextPageToken,messages/id')
    estimate_path = options.local_folder
    if not os.path.isdir(estimate_path):
      os.mkdir(estimate_path)
    messages_to_estimate = []
    #Determine which messages from the search we haven't processed before.
    print("GYB needs to examine %s messages" % len(messages_to_process))
    for message_num in messages_to_process:
      if not newDB and os.path.isfile(sqldbfile) and message_is_backed_up(message_num['id'], sqlcur,
        sqlconn, options.local_folder):
        pass
      else:
        messages_to_estimate.append(message_num['id'])
    print("GYB already has a backup of %s messages" %
      (len(messages_to_process) - len(messages_to_estimate)))
    getSizeOfMessages(messages_to_estimate, gmail)

  # CREATE-LABEL
  elif options.action == 'create-label':
    labels = options.label_restored
    for label in labels:
      createLabel(label)

if __name__ == '__main__':
  if sys.version_info[0] < 3 or sys.version_info[1] < 7:
    print('ERROR: GYB requires Python 3.7 or greater.')
    sys.exit(3)
  elif sys.version_info[1] >= 7:
    configure_utf8_stdio()
  if sys.platform.startswith('win'):
    multiprocessing.freeze_support()
  try:
    main(sys.argv[1:])
  except MemoryError:
    print('''ERROR: GYB ran out of memory during %s. Try the following:

1) Use a 64-bit version of GYB. It has access to more memory.
2) Add "--memory-limit 100" argument to GYB to reduce memory usage.''' % options.action)
    sys.exit(5)
  except ssl.SSLError as e:
    if e.reason == 'NO_PROTOCOLS_AVAILABLE':
      print('ERROR: %s - Please adjust your --tls-min-version and --tls-max-version arguments.' % e.reason)
    else:
      raise
  except KeyboardInterrupt:
    try:
      if options.action != 'backup':
        sqlconn.commit()
        sqlconn.close()
      print()
    except NameError:
      pass
    sys.exit(4)
