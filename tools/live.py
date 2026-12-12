#!/usr/bin/env python3
"""
leeg live — show Mundo matchup notes for whatever League state is active.

Modes (auto-detected, priority order):
  1. In-game        — polls Live Client Data API at https://127.0.0.1:2999
  2. Champ select   — reads the LCU lockfile and queries the local client
  3. Waiting        — idle until a client/game is detected

Usage:
    python3 live.py            # default: mundo
    python3 live.py --champ mundo
    python3 live.py --host 192.168.1.5
    python3 live.py --lockfile '/mnt/c/Riot Games/League of Legends/lockfile'

Quit with Ctrl-C.
"""

import argparse
import base64
import fcntl
import html
import http.server
import json
import logging
import logging.handlers
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import types
import urllib.request
from pathlib import Path
from urllib.error import URLError

try:
    import anthropic
    _ANTHROPIC_AVAILABLE = True
except ImportError:
    _ANTHROPIC_AVAILABLE = False

LEEG_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = LEEG_ROOT / 'data'

# Rotating log — max 1 MB, keep 3 backups. tail -f tools/leeg.log to watch live.
_log_handler = logging.handlers.RotatingFileHandler(
    Path(__file__).resolve().parent / 'leeg.log',
    maxBytes=1_000_000, backupCount=3, encoding='utf-8',
)
_log_handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s', datefmt='%H:%M:%S'))
log = logging.getLogger('leeg')
log.setLevel(logging.DEBUG)
log.addHandler(_log_handler)

POLL_SECONDS = 3
TIER_ORDER = {'Extreme': 0, 'Major': 1, 'Even': 2, 'Minor': 3, 'Tiny': 4}

# API championName → folder name, only when normalize() of the API name
# doesn't match the folder name. e.g. API says "DrMundo", folder is "mundo".
CHAMP_ALIASES = {
    'drmundo': 'mundo',
    'monkeyking': 'wukong',
}

# Primary damage type by normalized champion name. Used to pick the right
# variant from a champ's build.md (Standard / vs Heavy AP / vs Heavy AD).
# 'Mixed' contributes 0.5 to each side; champs not in this dict default to Mixed.
_AD = (
    "aatrox akshan ambessa aphelios ashe belveth briar caitlyn camille darius "
    "draven ezreal fiora gangplank garen gnar graves hecarim illaoi irelia "
    "jarvaniv jax jayce jhin jinx ksante kaisa kalista kayn khazix kindred "
    "kled leesin lucian masteryi missfortune naafiri nasus nidalee nilah "
    "nocturne olaf pantheon pyke qiyana quinn rammus reksai renekton rengar "
    "riven samira senna sett shyvana sion sivir skarner smolder talon tristana "
    "trundle tryndamere twitch udyr urgot varus vayne vi viego volibear warwick "
    "wukong monkeyking xayah xinzhao yasuo yone yorick yunara zaahen zed zeri"
).split()
_AP = (
    "ahri akali alistar amumu anivia annie aurelionsol aurora azir bard "
    "blitzcrank brand braum cassiopeia chogath diana ekko elise "
    "evelynn fiddlesticks fizz galio gragas gwen heimerdinger hwei ivern "
    "janna karma karthus kassadin katarina kayle kennen leblanc leona lillia "
    "lissandra lulu lux malphite malzahar maokai mel milio mordekaiser morgana "
    "nami nautilus neeko nunu nunuwillump orianna rakan rell renata renataglasc rumble "
    "ryze sejuani seraphine singed sona soraka swain sylas syndra tahmkench "
    "taliyah taric teemo twistedfate veigar velkoz vex viktor vladimir xerath "
    "locke yuumi zac ziggs zilean zoe zyra"
).split()
_MIXED = "corki drmundo kogmaw ornn poppy shaco shen thresh".split()
CHAMP_DAMAGE = {**{c: 'AD' for c in _AD}, **{c: 'AP' for c in _AP}, **{c: 'Mixed' for c in _MIXED}}

# Comp-aware threat tags. A champ can carry multiple tags (Warwick = HEALING +
# HARD-CC). Drives the TEAM THREATS block in the coach user message — the LLM
# uses these to justify slot-3/slot-4 counter-item pivots. Alias forms inline,
# matching the CHAMP_DAMAGE convention (Wukong needs both wukong+monkeyking,
# Renata needs both renata+renataglasc — Live API may surface either).
_HEALING = (
    "aatrox briar camille darius drmundo fiora gwen illaoi "
    "irelia janna karma masteryi milio mordekaiser nami nasus "
    "senna seraphine sett sona soraka swain sylas trundle tryndamere "
    "udyr vladimir volibear warwick xinzhao yorick yuumi zaahen"
).split()
_HARD_CC = (
    "ahri alistar amumu anivia annie ashe aurelionsol azir bard blitzcrank brand braum camille "
    "cassiopeia diana elise fiddlesticks galio gnar gragas hecarim heimerdinger "
    "ivern jarvaniv jax kennen kled leesin leona lillia lissandra lulu lux malphite "
    "malzahar maokai mordekaiser morgana nami nautilus neeko orianna ornn "
    "pantheon pyke rakan reksai rell renata renataglasc renekton riven ryze "
    "sejuani seraphine sett singed sion skarner sona "
    "syndra tahmkench taliyah thresh twistedfate urgot "
    "varus veigar velkoz vex vi viktor warwick wukong "
    "monkeyking xerath xinzhao zac zilean zoe zyra hwei mel zaahen"
).split()
_ATTACK_SPEED = (
    "aphelios belveth jax jinx kaisa kalista kayle kindred kogmaw masteryi "
    "olaf quinn samira shyvana tristana tryndamere twitch vayne xayah yasuo yone "
    "locke teemo yunara"
).split()
_TANK = (
    "alistar amumu chogath drmundo galio garen ksante malphite maokai "
    "nautilus nunu nunuwillump ornn poppy rammus rell sejuani shen sion skarner "
    "tahmkench taric volibear zac"
).split()
_ASSASSIN = (
    "akali ambessa aurora ekko evelynn fizz kassadin katarina kayn khazix leblanc naafiri nocturne "
    "pyke qiyana rengar shaco talon viego zed locke"
).split()
_CRIT = (
    "aphelios ashe caitlyn draven jhin jinx kaisa kindred missfortune "
    "samira sivir smolder tristana twitch vayne xayah yasuo yone zeri nilah yunara"
).split()
CHAMP_THREAT_TAGS = {}
for _tag, _list in (('HEALING', _HEALING), ('HARD-CC', _HARD_CC),
                    ('ATTACK-SPEED', _ATTACK_SPEED), ('TANK', _TANK),
                    ('ASSASSIN', _ASSASSIN), ('CRIT', _CRIT)):
    for _c in _list:
        CHAMP_THREAT_TAGS.setdefault(_c, []).append(_tag)
del _tag, _list, _c

# Champs whose Live API alias differs from their display-name normalization.
# The API may surface either form depending on patch/build path, so both must
# appear in any list driving classification (CHAMP_DAMAGE, CHAMP_THREAT_TAGS).
# The startup audit cross-checks for partial coverage here.
ALIAS_PAIRS = (
    ('wukong', 'monkeyking'),
    ('nunu', 'nunuwillump'),
    ('renata', 'renataglasc'),
)

# Items that amp healing dealt to enemies. Used to promote borderline healing
# threats (Aatrox + Bloodthirster, Vladimir + Riftmaker) so a single fed healer
# trips stacked_healing. Conservative on purpose — self-amp-only items
# (Spirit Visage, Death's Dance) do NOT promote since they don't change the
# team's healing output. Resolved against item_index by display name at runtime.
HEALING_AMP_ITEMS = {"Bloodthirster", "Ravenous Hydra", "Riftmaker", "Overlord's Bloodmail"}

# Items commonly cited as power spikes per role. Drives the SPIKES IN PLAY
# annotation in the coach user message — when an enemy holds one of these,
# their kill threat / siege power is meaningfully higher and the coach should
# weight macro decisions accordingly. Soft signal: missing entries just mean
# no annotation, no crash. Tune as patches land.
POWER_SPIKE_ITEMS = {
    # ADC
    "Infinity Edge", "The Collector", "Yun Tal Wildarrows", "Phantom Dancer",
    "Bloodthirster", "Lord Dominik's Regards", "Mortal Reminder",
    # Mage
    "Luden's Echo", "Stormsurge", "Liandry's Torment", "Shadowflame",
    "Rabadon's Deathcap",
    # Bruiser / fighter
    "Eclipse", "Stridebreaker", "Hullbreaker", "Sundered Sky",
    # Tank
    "Heartsteel", "Sunfire Aegis", "Jak'Sho, The Protean", "Spirit Visage",
    "Kaenic Rookern",
    # Assassin
    "Hubris", "Voltaic Cyclosword", "Edge of Night", "Profane Hydra",
}

# Counter-item suggestions per enemy threat tag, filtered by player class so
# Bramble Vest / Thornmail are 'all' — valid for any frontline (tank or bruiser).
# Drives the BUILD COUNCIL inline annotation in the coach user message — the
# coach picks from here when no `## Situational item swaps` rule applies in
# the player's build.md. Each entry: (item_name, applies_to_class, reason).
# `applies_to_class` ∈ {'tank', 'bruiser', 'marksman', 'mage', 'assassin', 'all'}.
# Item names are canonical (CDragon-resolvable via resolve_item_id).
COUNTER_ITEMS_BY_TAG = {
    'HEALING': [
        ('Bramble Vest', 'tank', 'cheap grievous wounds component'),
        ('Bramble Vest', 'bruiser', 'cheap grievous wounds component'),
        ('Thornmail', 'tank', 'grievous + reflect AA dmg'),
        ('Thornmail', 'bruiser', 'grievous + reflect AA dmg'),
        ('Chempunk Chainsword', 'bruiser', 'grievous + sustain'),
        ('Mortal Reminder', 'marksman', 'grievous + armor pen'),
        ('Morellonomicon', 'mage', 'grievous + AP/HP'),
        ('Oblivion Orb', 'mage', 'cheap grievous component'),
    ],
    'HARD-CC': [
        ("Mercury's Treads", 'all', 'tenacity boots'),
        ("Sterak's Gage", 'bruiser', 'shield + tenacity passive'),
        ('Quicksilver Sash', 'marksman', 'cleanse hard CC'),
        ('Mercurial Scimitar', 'marksman', 'cleanse + lifesteal'),
    ],
    'ATTACK-SPEED': [
        ('Frozen Heart', 'tank', 'AS aura + mana/CDR'),
        ("Randuin's Omen", 'tank', 'AS slow + crit reduction'),
        ('Plated Steelcaps', 'all', 'AA dmg reduction boots'),
    ],
    'TANK': [
        ("Lord Dominik's Regards", 'marksman', '%max HP true dmg'),
        ('Blade of the Ruined King', 'marksman', '%current HP shred'),
        ('Black Cleaver', 'bruiser', 'armor shred + HP'),
        ("Liandry's Torment", 'mage', '%max HP burn'),
    ],
    'ASSASSIN': [
        ('Guardian Angel', 'marksman', 'revive vs burst combo'),
        ("Zhonya's Hourglass", 'mage', 'stasis vs burst'),
    ],
    'CRIT': [
        ("Randuin's Omen", 'tank', 'crit dmg reduction'),
        ('Plated Steelcaps', 'all', 'AA dmg reduction'),
    ],
}

# Damage-type counters, keyed by classify_enemy — so a fed Teemo gets an MR
# counter for a tank, which no archetype tag offered. Kept out of
# COUNTER_ITEM_NORMS: Spirit Visage / Jak'Sho / GA are ordinary path and swap
# items, and validate_counter_citation would demand an enemy citation for them.
COUNTER_ITEMS_BY_DAMAGE = {
    'AP-DAMAGE': [
        ('Spirit Visage', 'tank', 'MR + boosts your healing'),
        ('Force of Nature', 'tank', 'stacking MR + move speed'),
        ("Jak'Sho, The Protean", 'tank', 'armor + MR, grows in long fights'),
        ('Spirit Visage', 'bruiser', 'MR + boosts your healing'),
        ('Maw of Malmortius', 'marksman', 'magic shield + MR'),
        ('Mercurial Scimitar', 'marksman', 'MR + cleanse'),
    ],
    'AD-DAMAGE': [
        ('Thornmail', 'tank', 'armor + reflect AA dmg'),
        ("Dead Man's Plate", 'tank', 'armor + move speed'),
        ("Randuin's Omen", 'tank', 'armor + crit reduction'),
        ('Guardian Angel', 'marksman', 'revive + armor'),
    ],
}


# Flat set of normalized counter-item names. Used by validate_counter_citation
# to detect when the LLM has added a counter to live_build.
COUNTER_ITEM_NORMS = {
    re.sub(r'[^a-z0-9]', '', n.lower())
    for entries in COUNTER_ITEMS_BY_TAG.values()
    for (n, _cls, _r) in entries
}

# normalized counter-item name -> set of applicable classes. Used by the
# class-aware branch of validate_counter_citation. If a counter's class set
# contains neither 'all' nor the player's class, the validator rejects
# regardless of whether the LLM cited a priority enemy. Stops out-of-class
# hallucinations (e.g. Lord Dominik's added to a tank Mundo build).
COUNTER_ITEM_CLASSES = {}
for _entries in COUNTER_ITEMS_BY_TAG.values():
    for (_name, _cls, _reason) in _entries:
        _norm = re.sub(r'[^a-z0-9]', '', _name.lower())
        COUNTER_ITEM_CLASSES.setdefault(_norm, set()).add(_cls)
del _entries, _name, _cls, _reason, _norm


def _player_class(champ_name):
    """Derive a coarse class for COUNTER_ITEMS_BY_TAG filtering. Uses the
    existing _TANK / _ASSASSIN / _CRIT lists and CHAMP_DAMAGE archetype.
    Returns one of: 'tank', 'assassin', 'marksman', 'mage', 'bruiser'.
    Default 'bruiser' when nothing matches — closest neutral fallback."""
    n = normalize(champ_name or '')
    if not n:
        return 'bruiser'
    if n in _TANK:
        return 'tank'
    if n in _ASSASSIN:
        return 'assassin'
    archetype = CHAMP_DAMAGE.get(n)
    if archetype == 'AD' and n in _CRIT:
        return 'marksman'
    if archetype == 'AP':
        return 'mage'
    return 'bruiser'


# Generic class-template fallback. Used when the player picks a champion
# without a curated <champ>/ folder — `Coach.maybe_trigger` substitutes a
# synthetic folder name `_default_<class>` so the coach still fires with
# class-appropriate generic content. Curated folders override these. The
# templates are deliberately short — the per-game user message (BUILD
# COUNCIL, MATCHUP DATA, etc.) carries the precision; this is a scaffold.
CLASS_DEFAULT_PREFIX = '_default_'

_TANK_BUILD_MD = """# Generic tank build

## Build

### Standard
- Heartsteel
- Spirit Visage
- Kaenic Rookern
- Thornmail
- Jak'Sho, The Protean

Boots: Plated Steelcaps vs heavy AD; Mercury's Treads vs heavy AP / hard CC.

## Situational item swaps
(Per-game counter-item suggestions are computed from BUILD COUNCIL in the
user message; no hand-tuned swap list exists for the generic tank template.)
"""

_TANK_PLAYBOOK_MD = """# Generic tank playbook

## Win conditions
- Frontline for your carries in fights — body block skillshots, soak damage.
- Engage objectives. Tanks start the fight; don't wait to be engaged.
- Stay alive. A dead tank loses the fight.

## Side selection
- Group with your team when objectives are up. Splitpushing as a tank wastes your kit.
- Late game, stay near your carries — they need your peel.
"""

_BRUISER_BUILD_MD = """# Generic bruiser build

## Build

### Standard
- Stridebreaker
- Sterak's Gage
- Black Cleaver
- Death's Dance
- Spirit Visage

Boots: Plated Steelcaps vs heavy AD; Mercury's Treads vs heavy AP / hard CC.

## Situational item swaps
(Per-game counter-item suggestions are computed from BUILD COUNCIL in the
user message.)
"""

_BRUISER_PLAYBOOK_MD = """# Generic bruiser playbook

## Win conditions
- Side-lane pressure mid-game; force the enemy to respond with two members.
- In teamfights, dive the carry — you have the durability to survive their kit.
- Trade aggressively when their cooldowns are down, disengage when they're up.

## Side selection
- Splitpush mid-game; group only when an objective is critical.
- Late game, depending on your team comp, either dive backline or peel for your ADC.
"""

_MARKSMAN_BUILD_MD = """# Generic marksman build

## Build

### Standard
- Kraken Slayer
- Phantom Dancer
- Infinity Edge
- Lord Dominik's Regards
- Bloodthirster

Boots: Berserker's Greaves; swap to Plated Steelcaps if their AAs are killing you.

## Situational item swaps
(Per-game counter-item suggestions are computed from BUILD COUNCIL in the
user message.)
"""

_MARKSMAN_PLAYBOOK_MD = """# Generic marksman playbook

## Win conditions
- Scale to your 3-item spike, then damage the enemy team uninterrupted.
- Position behind your frontline; never the closest target.
- Take objectives — drakes, towers — when the enemy team is dead or rotated.

## Side selection
- Group bot for drake/tower mid-game.
- Late game, group with your team — splitpushing dies to assassins.
"""

_MAGE_BUILD_MD = """# Generic mage build

## Build

### Standard
- Luden's Echo
- Shadowflame
- Rabadon's Deathcap
- Zhonya's Hourglass
- Void Staff

Boots: Sorcerer's Shoes; swap Mercury's Treads vs heavy AP / hard CC.

## Situational item swaps
(Per-game counter-item suggestions are computed from BUILD COUNCIL in the
user message.)
"""

_MAGE_PLAYBOOK_MD = """# Generic mage playbook

## Win conditions
- Land your key spells (stuns, roots, poke) — your damage scales with hits, not auto-attacks.
- Bursting the enemy carry mid-fight wins teamfights for you.
- Use Zhonya's defensively when assassins dive you; bait their cooldowns.

## Side selection
- Group mid for objectives; mages have weak side-lane presence.
- Late game, position from max range and zone the enemy carries.
"""

_ASSASSIN_BUILD_MD = """# Generic assassin build

## Build

### Standard
- Profane Hydra
- Youmuu's Ghostblade
- Edge of Night
- Voltaic Cyclosword
- Serylda's Grudge

Boots: Ionian Boots of Lucidity; Mercury's Treads vs heavy CC.

## Situational item swaps
(Per-game counter-item suggestions are computed from BUILD COUNCIL in the
user message.)
"""

_ASSASSIN_PLAYBOOK_MD = """# Generic assassin playbook

## Win conditions
- Roam mid-game to snowball side-lane leads into team kills.
- Pick off isolated enemies; never engage 1v3.
- Blow up the carry in fights, then disengage — you can't sustain a long fight.

## Side selection
- Splitpush when ahead; rotate to fights only when you can flank.
- Late game, look for picks before objectives — a dead carry = free baron.
"""

CLASS_TEMPLATES = {
    'tank':      {'build_md': _TANK_BUILD_MD,     'playbook_md': _TANK_PLAYBOOK_MD},
    'bruiser':   {'build_md': _BRUISER_BUILD_MD,  'playbook_md': _BRUISER_PLAYBOOK_MD},
    'marksman':  {'build_md': _MARKSMAN_BUILD_MD, 'playbook_md': _MARKSMAN_PLAYBOOK_MD},
    'mage':      {'build_md': _MAGE_BUILD_MD,     'playbook_md': _MAGE_PLAYBOOK_MD},
    'assassin':  {'build_md': _ASSASSIN_BUILD_MD, 'playbook_md': _ASSASSIN_PLAYBOOK_MD},
}


def is_synthetic_folder(folder):
    return bool(folder and folder.startswith(CLASS_DEFAULT_PREFIX))


def synthetic_class_from_folder(folder):
    """Extract class name from a `_default_<class>` synthetic folder name.
    Returns None for non-synthetic names."""
    if not is_synthetic_folder(folder):
        return None
    return folder[len(CLASS_DEFAULT_PREFIX):]


TIER_COLOR = {
    'Extreme': '\033[91m',  # red
    'Major':   '\033[93m',  # yellow
    'Even':    '\033[97m',  # white
    'Minor':   '\033[96m',  # cyan
    'Tiny':    '\033[90m',  # grey
}
RESET = '\033[0m'
BOLD = '\033[1m'
DIM = '\033[2m'

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE

# ─── utilities ──────────────────────────────────────────────────────────────

def normalize(name):
    return re.sub(r'[^a-z0-9]', '', (name or '').lower())


def truncate(body, limit):
    body = re.sub(r'\s+', ' ', body).strip()
    if len(body) <= limit:
        return body
    return body[:limit].rsplit(' ', 1)[0] + '…'


_ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')


def _visible_len(s):
    return len(_ANSI_RE.sub('', s))


def wrap_line(line, width, continuation_indent='  '):
    """Word-wrap one line to `width` visible chars. ANSI escapes don't count
    toward width. Wrapped continuation lines are prefixed with `continuation_indent`.
    Returns a list of output lines (no trailing newlines)."""
    if _visible_len(line) <= width or width <= len(continuation_indent) + 4:
        return [line]
    # Tokenize, preserving ANSI runs as zero-width tokens attached to the next word.
    tokens = re.split(r'(\s+)', line)
    out_lines = []
    cur = ''
    cur_vis = 0
    first = True
    for tok in tokens:
        if not tok:
            continue
        tok_vis = _visible_len(tok)
        prefix_room = width if first else width - len(continuation_indent)
        if cur and cur_vis + tok_vis > prefix_room:
            out_lines.append(cur if first else continuation_indent + cur)
            first = False
            # don't carry leading whitespace onto a fresh line
            if tok.strip() == '':
                cur = ''
                cur_vis = 0
                continue
            cur = tok
            cur_vis = tok_vis
        else:
            cur += tok
            cur_vis += tok_vis
    if cur:
        out_lines.append(cur if first else continuation_indent + cur)
    return out_lines


def _clean_db_note(text, max_bullets=8, max_sentences=5):
    """Strip markdown headers; preserve bullet structure if present, otherwise
    split prose into one sentence per line. Returns a string with embedded
    newlines (each line is one bullet/sentence; first line carries no indent
    so the [kit] marker can sit on the same line)."""
    raw = [l for l in text.splitlines() if not l.lstrip().startswith('#')]
    bullets = []
    for l in raw:
        stripped = l.strip()
        if not stripped:
            continue
        if stripped.startswith(('-', '*', '•')):
            bullets.append('• ' + stripped.lstrip('-*• ').strip())
    if bullets:
        return '\n  '.join(bullets[:max_bullets])
    # Fallback: prose split into sentences.
    collapsed = re.sub(r'\s+', ' ', ' '.join(raw)).strip()
    sentences = [s.strip() for s in re.split(r'(?<=[.!?])\s+', collapsed) if s.strip()]
    return '\n  '.join(sentences[:max_sentences])


def windows_host_ip():
    """On WSL2, /etc/resolv.conf nameserver typically points at the Windows host."""
    try:
        with open('/etc/resolv.conf') as f:
            for line in f:
                if line.startswith('nameserver '):
                    return line.split()[1].strip()
    except OSError:
        pass
    return None


def candidate_hosts(explicit=None):
    if explicit:
        return [explicit]
    hosts = ['127.0.0.1']
    wh = windows_host_ip()
    if wh and wh not in hosts:
        hosts.append(wh)
    return hosts


_PORTPROXY_PS1_SRC = Path(__file__).with_name('portproxy_fix.ps1')
_PORTPROXY_PS1_WSL = '/mnt/c/Windows/Temp/leeg_portproxy_fix.ps1'
_PORTPROXY_PS1_WIN = r'C:\Windows\Temp\leeg_portproxy_fix.ps1'


def portproxy_listening(gateway):
    """True/False whether Windows has a listener on <gateway>:2999; None if netstat can't run."""
    try:
        out = subprocess.run(['netstat.exe', '-ano', '-p', 'TCP'], capture_output=True,
                             text=True, timeout=10, cwd='/mnt/c').stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return bool(re.search(rf'\s{re.escape(gateway)}:2999\s+\S+\s+LISTENING', out))


def ensure_portproxy(gateway):
    """Win10 WSL: after a reboot the netsh portproxy rule persists but isn't bound.
    If nothing listens on <gateway>:2999, launch portproxy_fix.ps1 elevated (UAC prompt).
    Returns a status string for display, or None if the proxy is fine / not applicable."""
    if not gateway or gateway.startswith('127.') or not _PORTPROXY_PS1_SRC.exists():
        return None
    state = portproxy_listening(gateway)
    if state is not False:
        return None
    try:
        shutil.copyfile(_PORTPROXY_PS1_SRC, _PORTPROXY_PS1_WSL)
        subprocess.run(
            ['powershell.exe', '-NoProfile', '-Command',
             f"Start-Process powershell.exe -Verb RunAs -Wait -WindowStyle Hidden "
             f"-ArgumentList '-NoProfile -ExecutionPolicy Bypass -File {_PORTPROXY_PS1_WIN}'"],
            capture_output=True, timeout=120, cwd='/mnt/c')
    except (OSError, subprocess.SubprocessError) as exc:
        return f'portproxy re-bind failed: {type(exc).__name__}'
    if portproxy_listening(gateway):
        return f'portproxy re-bound on {gateway}:2999'
    return f'portproxy still not listening on {gateway}:2999 (UAC declined?) — see C:\\Windows\\Temp\\leeg_portproxy.log'


# ─── matchup parsing ────────────────────────────────────────────────────────

def parse_matchups(md_path):
    """Return {normalized_name: (display_name, body, tier)}."""
    text = md_path.read_text()
    sections = {}
    current_tier = None
    current_champ = None
    buffer = []
    for line in text.splitlines():
        if line.startswith('## '):
            if current_champ:
                sections[normalize(current_champ)] = (current_champ, '\n'.join(buffer).strip(), current_tier)
                current_champ, buffer = None, []
            header = line[3:].strip()
            current_tier = None
            for t in TIER_ORDER:
                if header.lower().startswith(t.lower()):
                    current_tier = t
                    break
        elif line.startswith('### '):
            if current_champ:
                sections[normalize(current_champ)] = (current_champ, '\n'.join(buffer).strip(), current_tier)
            current_champ = line[4:].strip()
            buffer = []
        else:
            buffer.append(line)
    if current_champ:
        sections[normalize(current_champ)] = (current_champ, '\n'.join(buffer).strip(), current_tier)
    return sections


# ─── TTS (ElevenLabs or Edge TTS neural voices via powershell.exe from WSL) ──

TTS_VOICE = os.environ.get('LEEG_TTS_VOICE', 'en-US-AvaMultilingualNeural')  # edge-tts fallback
ELEVENLABS_VOICE = os.environ.get('LEEG_ELEVENLABS_VOICE', 'gllMMawbYGTja23oQ3Vu')  # Crystal
_tts_proc = None
_tts_lock = threading.Lock()
_tts_last_error = None
# Rotate between two MP3 slots so a new write never races with the file
# that WinMCI currently has open for playback.
_MP3_SLOTS = (
    '/mnt/c/Windows/Temp/leeg_tts_0.mp3',
    '/mnt/c/Windows/Temp/leeg_tts_1.mp3',
)
_WIN_MP3_SLOTS = (
    r'C:\Windows\Temp\leeg_tts_0.mp3',
    r'C:\Windows\Temp\leeg_tts_1.mp3',
)
_mp3_slot = 0


def _tts_mode():
    """Return which TTS backend will be used: 'elevenlabs', 'edge-tts', or 'sapi'."""
    if os.environ.get('ELEVENLABS_API_KEY'):
        try:
            import elevenlabs  # noqa: F401
            return 'elevenlabs'
        except ImportError:
            pass
    try:
        import edge_tts  # noqa: F401
        return 'edge-tts'
    except ImportError:
        pass
    return 'sapi'

_PS1 = r'C:\Windows\Temp\leeg_tts.ps1'
# PS1 takes -f <path>; closes any stale MCI device before opening the new file
# so the alias is always fresh and there's no leftover lock from a previous call.
_PS1_CONTENT = """\
param([string]$f)
Add-Type -TypeDefinition 'using System; using System.Runtime.InteropServices; public class WinMCI { [DllImport("winmm.dll", CharSet=CharSet.Auto)] public static extern int mciSendString(string cmd, System.Text.StringBuilder ret, int retLen, IntPtr cb); }'
[WinMCI]::mciSendString('close leeg', $null, 0, [IntPtr]::Zero) | Out-Null
[WinMCI]::mciSendString("open `"$f`" type mpegvideo alias leeg", $null, 0, [IntPtr]::Zero) | Out-Null
[WinMCI]::mciSendString('play leeg wait', $null, 0, [IntPtr]::Zero) | Out-Null
[WinMCI]::mciSendString('close leeg', $null, 0, [IntPtr]::Zero) | Out-Null
"""


def warmup_tts():
    """Write the PS1 script to disk at startup so it's ready for the first call."""
    try:
        with open('/mnt/c/Windows/Temp/leeg_tts.ps1', 'w') as f:
            f.write(_PS1_CONTENT)
    except Exception:
        pass


def _speak_worker(text):
    global _tts_proc, _tts_last_error, _mp3_slot
    with _tts_lock:
        if _tts_proc is not None:
            try:
                _tts_proc.kill()
            except Exception:
                pass
            _tts_proc = None
        # Pick the slot that isn't currently playing, then advance for next call.
        slot = _mp3_slot
        _mp3_slot = 1 - _mp3_slot

    mp3_wsl = _MP3_SLOTS[slot]
    mp3_win = _WIN_MP3_SLOTS[slot]
    mp3_written = False

    # 1. ElevenLabs
    el_key = os.environ.get('ELEVENLABS_API_KEY')
    if el_key:
        try:
            from elevenlabs.client import ElevenLabs
            from elevenlabs import VoiceSettings
            el = ElevenLabs(api_key=el_key)
            audio = el.text_to_speech.convert(
                text=text, voice_id=ELEVENLABS_VOICE, model_id='eleven_flash_v2_5',
                voice_settings=VoiceSettings(stability=0.40, similarity_boost=0.75, style=0.60, use_speaker_boost=True, speed=1.0),
            )
            with open(mp3_wsl, 'wb') as f:
                for chunk in audio:
                    f.write(chunk)
            mp3_written = True
            _tts_last_error = None
        except Exception as exc:
            _tts_last_error = f'elevenlabs: {type(exc).__name__}: {str(exc)[:80]}'

    # 2. edge-tts fallback
    if not mp3_written:
        try:
            import asyncio
            import edge_tts
            asyncio.run(edge_tts.Communicate(text, TTS_VOICE).save(mp3_wsl))
            mp3_written = True
            _tts_last_error = None
        except ImportError:
            pass
        except Exception as exc:
            _tts_last_error = f'edge-tts: {type(exc).__name__}: {str(exc)[:80]}'

    # 3. Play MP3 via PS1 script — if Popen succeeds, always return (don't fall to SAPI
    # just because proc.wait() timed out or was interrupted after audio already started)
    if mp3_written:
        try:
            proc = subprocess.Popen(
                ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                 '-WindowStyle', 'Hidden', '-File', _PS1, '-f', mp3_win],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            _tts_last_error = f'playback: {type(exc).__name__}: {str(exc)[:80]}'
        else:
            with _tts_lock:
                _tts_proc = proc
            try:
                proc.wait(timeout=30)
            except Exception:
                pass
            finally:
                with _tts_lock:
                    if _tts_proc is proc:
                        _tts_proc = None
            return

    # 4. SAPI inline fallback (no MP3 needed)
    safe = re.sub(r'["\'\\\r\n]', ' ', text).strip()
    try:
        subprocess.Popen(
            ['powershell.exe', '-NoProfile', '-WindowStyle', 'Hidden', '-Command',
             f'Add-Type -AssemblyName System.Speech; (New-Object System.Speech.Synthesis.SpeechSynthesizer).Speak("{safe}")'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        _tts_last_error = None
    except Exception as exc:
        _tts_last_error = f'sapi: {type(exc).__name__}: {str(exc)[:80]}'


def _normalize_for_tts(text):
    """Expand gaming shorthand so it reads naturally aloud."""
    text = re.sub(r'([.!?]) · ', r'\1 ', text)   # already punctuated — just space
    text = re.sub(r' · ', '. ', text)             # no punctuation — add period
    text = text.replace(' — ', ', ').replace('—', ', ')
    text = re.sub(r' - ', ', ', text)             # spaced hyphen → pause
    text = re.sub(r'-{2,}', ', ', text)           # double/triple hyphen
    text = re.sub(r'(?<=[a-zA-Z])-(?=[a-zA-Z])', ' ', text)  # compound words: face-tank → face tank
    text = re.sub(r'(\d+)/(\d+)/(\d+)', r'\1 and \2 and \3', text)  # KDA
    text = re.sub(r'(\d+)/(\d+)', r'\1 and \2', text)               # K/D
    text = re.sub(r'\((\d+)s\)', r'\1 seconds', text)
    text = re.sub(r'(\d+)s\b', r'\1 seconds', text)
    text = re.sub(r'\((\d+)g\b\)', r'\1 gold', text)
    text = re.sub(r'(\d+)g\b', r'\1 gold', text)
    text = re.sub(r'\blvl\b', 'level', text, flags=re.IGNORECASE)
    text = re.sub(r'\bcs\b', 'CS', text)
    text = re.sub(r'(\d+)%', r'\1 percent', text)
    text = text.replace('(', '').replace(')', '')
    text = re.sub(r'\s{2,}', ' ', text)           # collapse any double spaces left behind
    return text.strip()


def speak_async(text):
    """Speak text via ElevenLabs (or Edge TTS fallback). Interrupts any current playback."""
    safe = re.sub(r'["\\\r\n]', ' ', text).strip()
    if not safe:
        return
    threading.Thread(target=_speak_worker, args=(_normalize_for_tts(safe),), daemon=True).start()


# ─── champ folder discovery & lazy loading ──────────────────────────────────

def available_champs():
    """Folder names under LEEG_ROOT that contain a build.md or matchups.md."""
    return sorted(
        d.name for d in LEEG_ROOT.iterdir()
        if d.is_dir() and ((d / 'matchups.md').exists() or (d / 'build.md').exists())
    )


def champ_to_folder(api_name, available):
    """Resolve a Live/LCU championName to a leeg/<folder> name, or None."""
    if not api_name:
        return None
    norm = normalize(api_name)
    for folder in available:
        if normalize(folder) == norm:
            return folder
    aliased = CHAMP_ALIASES.get(norm)
    if aliased and aliased in available:
        return aliased
    return None


def parse_rune_pages(build_path):
    """build.md '## Runes' -> [{'name', 'lines', 'text'}]. One page per '### ' heading;
    a section with no subheadings is one page named 'Runes'. Markdown bold stripped."""
    m = re.search(r'^## Runes\s*$(.*?)(?=^## |\Z)', build_path.read_text(), re.M | re.S)
    if not m:
        return []
    pages, cur = [], None
    for ln in m.group(1).splitlines():
        if ln.startswith('### '):
            cur = {'name': ln[4:].strip(), 'lines': []}
            pages.append(cur)
        elif ln.strip() and not ln.strip().startswith('**Notes'):
            if cur is None:
                cur = {'name': 'Runes', 'lines': []}
                pages.append(cur)
            cur['lines'].append(re.sub(r'\*\*', '', ln.strip().lstrip('- ').strip()))
    for pg in pages:
        pg['text'] = ' '.join(pg['lines'])
    return pages


def rune_hints(pages, laner_name, laner_note):
    """Verbatim sentences tying runes to this laner — from your matchup note (any
    sentence naming a rune page) and from rune pages that name the laner. Shown as
    quotes, never turned into a pick: 'not into Aatrox' must not read as 'Aatrox'."""
    keys = set()
    for pg in pages:
        head = re.split(r'[(]', pg['name'])[0].strip()
        if head and head.lower() not in ('runes', 'standard', 'standard (default)'):
            keys.add(head.lower())
            keys.add(head.split()[0].lower())
    keys |= {'grasp', 'rune', 'stormraider'}
    out = []
    for sent in re.split(r'(?<=[.!?])\s+', laner_note or ''):
        if any(k in sent.lower() for k in keys):
            out.append({'from': 'your notes', 'text': sent.strip()})
    ln = normalize(laner_name or '')
    for pg in pages:
        for sent in re.split(r'(?<=[.!?;])\s+', pg['text']):
            if ln and ln in normalize(sent):
                out.append({'from': pg['name'], 'text': sent.strip()})
    return out[:4]


def load_champ_data(champ_folder, cache):
    """Lazy-load + cache matchups and build variants for a champ folder.
    Synthetic `_default_<class>` folders read from in-code CLASS_TEMPLATES
    instead of disk — used as fallback when the player picks a non-curated
    champion."""
    if champ_folder in cache:
        return cache[champ_folder]
    if is_synthetic_folder(champ_folder):
        cache[champ_folder] = _synthesize_class_cdata(synthetic_class_from_folder(champ_folder))
        return cache[champ_folder]
    matchups_path = LEEG_ROOT / champ_folder / 'matchups.md'
    build_path = LEEG_ROOT / champ_folder / 'build.md'
    playbook_path = LEEG_ROOT / champ_folder / 'playbook.md'
    cache[champ_folder] = {
        'matchups': parse_matchups(matchups_path) if matchups_path.exists() else {},
        'build_variants': parse_build_variants(build_path) if build_path.exists() else [],
        'swaps': parse_swap_rules(build_path),
        'item_pool': _parse_build_item_pool(build_path.read_text()) if build_path.exists() else set(),
        'runes': parse_rune_pages(build_path) if build_path.exists() else [],
        'win_conditions': parse_playbook_section(playbook_path, 'Win conditions'),
        'side_selection': parse_playbook_section(playbook_path, 'Side selection'),
    }
    return cache[champ_folder]


# ─── damage profile + build variant picking ─────────────────────────────────

def classify_enemy(name, items, item_index):
    """Per-enemy damage type. Items override archetype once ≥2 of one type.
    Returns 'Tank' when non-starter tank-item gold reaches TANK_GOLD_MIN and is at
    least double the damage-item gold — e.g. tank Malphite (Bramble + Steelcaps)
    stays 'AP' by archetype forever otherwise, inflating the AP count."""
    fallback = CHAMP_DAMAGE.get(normalize(name))
    if not items or not item_index:
        return fallback
    ap_items = ad_items = 0
    tank_gold = dmg_gold = 0
    for item in items:
        item_id = (item or {}).get('itemID')
        if not item_id:
            continue
        info = item_index.get(item_id) or {}
        kind = info.get('damage')
        if kind == 'AP':
            ap_items += 1
        elif kind == 'AD':
            ad_items += 1
        if normalize(info.get('name', '')) in _STARTER_ITEM_NAMES:
            continue
        if kind == 'Tank':
            tank_gold += info.get('cost', 0)
        elif kind in ('AP', 'AD'):
            dmg_gold += info.get('cost', 0)
    if ap_items >= 2 and ad_items >= 2:
        return 'Mixed'
    if ap_items >= 2 and ad_items < 2:
        return 'AP'
    if ad_items >= 2 and ap_items < 2:
        return 'AD'
    if tank_gold >= TANK_GOLD_MIN and tank_gold >= 2 * dmg_gold:
        return 'Tank'
    return fallback


def _builds_damage(items, item_index):
    """True once an enemy holds 2+ AP or 2+ AD items (same threshold classify_enemy uses)."""
    if not items or not item_index:
        return False
    kinds = [(item_index.get((i or {}).get('itemID')) or {}).get('damage') for i in items]
    return kinds.count('AP') >= 2 or kinds.count('AD') >= 2


# Non-starter tank-item gold needed before an enemy reads as tank-built.
# 1500 ~ first back with Bramble/Steelcaps/Chain Vest; one component isn't enough.
TANK_GOLD_MIN = 1500


def has_ap_assassin(enemies, item_index=None):
    """True if any enemy reads AP (items-aware) and carries the ASSASSIN threat tag."""
    return any(kind == 'AP' and 'ASSASSIN' in (CHAMP_THREAT_TAGS.get(normalize(name)) or [])
               for name, kind in enemy_damage_kinds(enemies, item_index).items())


def enemy_damage_kinds(enemies, item_index=None):
    """{display_name: 'AP'|'AD'|'Mixed'|'Tank'} for enemies with a known kind."""
    kinds = {}
    for e in enemies:
        name = e.get('championName', '')
        if not name:
            continue
        kind = classify_enemy(name, e.get('items') or [], item_index) if item_index else CHAMP_DAMAGE.get(normalize(name))
        if kind:
            kinds[name] = kind
    return kinds


# In _TANK for counter-items, but their kits are damage from level 1 — never discounted.
_DAMAGE_TANKS = {'garen', 'volibear'}


def _unbuilt_tank(name, items, item_index):
    """Tank archetype that hasn't shown a damage build yet (counts half in the profile)."""
    n = normalize(name)
    return n in _TANK and n not in _DAMAGE_TANKS and not _builds_damage(items, item_index)


def count_tanks(enemies, item_index=None):
    """Enemies that are tank-built, or tank archetypes not yet building damage."""
    return sum(
        1 for e in enemies
        if classify_enemy(e.get('championName', ''), e.get('items') or [], item_index) == 'Tank'
        or _unbuilt_tank(e.get('championName', ''), e.get('items') or [], item_index)
    )


def count_hard_cc(enemies):
    """Enemies whose threat tags include HARD-CC (archetype tags plus item-earned ones)."""
    return sum(1 for e in enemies if 'HARD-CC' in enemy_threat_tags(e))


def comp_breakdown(enemies, item_index=None):
    """'AD Briar, Yone, Ashe · AP Mel · tank Ornn' — names per damage kind. The
    profile's ap/ad are build-picker weights (Mixed = 0.5, unbuilt tank = half),
    which read like nonsense headcounts on screen. Unbuilt tank archetypes show as tank."""
    groups = {}
    for name, kind in enemy_damage_kinds(enemies, item_index).items():
        e = next((x for x in enemies if x.get('championName') == name), {})
        if kind != 'Tank' and _unbuilt_tank(name, e.get('items'), item_index):
            kind = 'Tank'
        groups.setdefault(kind, []).append(name)
    return ' · '.join(f'{k if k in ("AD", "AP") else k.lower()} {", ".join(groups[k])}'
                      for k in ('AD', 'AP', 'Mixed', 'Tank') if k in groups)


def compute_damage_profile(enemies, item_index=None):
    """enemies: list of dicts each with 'championName' and optional 'items'.
    Returns ('AP'|'AD'|'Standard', ap_count, ad_count, n_known, n_items_overrides).
    n_items_overrides = how many enemies had their archetype changed by their items."""
    ap = ad = 0.0
    known = 0
    overrides = 0
    for e in enemies:
        name = e.get('championName', '')
        if not name:
            continue
        items = e.get('items') or []
        archetype = CHAMP_DAMAGE.get(normalize(name))
        kind = classify_enemy(name, items, item_index) if item_index else archetype
        if kind is None:
            continue
        known += 1
        if archetype is not None and kind != archetype:
            overrides += 1
        # Tank archetypes (Amumu, Maokai, Mundo) count half until items show a damage build —
        # otherwise a 3-tank comp reads "full AP" before anyone has finished a tank item.
        w = 0.5 if _unbuilt_tank(name, items, item_index) else 1.0
        if kind == 'AP':
            ap += w
        elif kind == 'AD':
            ad += w
        elif kind == 'Tank':
            pass  # tank-built: deals little damage of either type
        else:  # Mixed
            ap += 0.5 * w
            ad += 0.5 * w
    # AD needs 4: 3 AD + Thresh/Lulu (Mixed 0.5) read "full AD" and skipped
    # Mundo's Warmog's path with an Ahri on the team. 3-AP comps have their own
    # branch in pick_build_variant, so AP stays at 3.5.
    if ap >= 3.5:
        label = 'AP'
    elif ad >= 4:
        label = 'AD'
    else:
        label = 'Standard'
    return label, ap, ad, known, overrides


def compute_team_threats(enemies, item_index=None):
    """Tag enemies by archetype (HEALING / HARD-CC / ATTACK-SPEED / TANK /
    ASSASSIN / CRIT) for the coach's TEAM THREATS block. Returns a dict with
    `tags` (tag -> [display names]), `counts`, roll-up `flags`, and
    `item_promotions` (champs whose healing items justify treating a single
    healer as stacked)."""
    tags = {}
    item_promotions = []

    healing_amp_ids = set()
    if item_index:
        for iid, info in item_index.items():
            if iid >= 200000:  # ARAM variants
                continue
            if (info or {}).get('name') in HEALING_AMP_ITEMS:
                healing_amp_ids.add(iid)

    for e in enemies:
        name = e.get('championName') or ''
        if not name:
            continue
        norm = normalize(name)
        threat_tags = enemy_threat_tags(e)
        if 'HEALING' in threat_tags and healing_amp_ids:
            for it in (e.get('items') or []):
                iid = (it or {}).get('itemID')
                if iid in healing_amp_ids:
                    info = item_index.get(iid) or {}
                    item_promotions.append((name, 'HEALING', info.get('name', '?')))
                    break
        for tag in threat_tags:
            tags.setdefault(tag, []).append(name)

    counts = {tag: len(v) for tag, v in tags.items()}
    flags = {
        'stacked_healing': counts.get('HEALING', 0) >= 2 or bool(item_promotions),
        'attack_speed_stacked': counts.get('ATTACK-SPEED', 0) >= 2,
        'heavy_hard_cc': counts.get('HARD-CC', 0) >= 2,
        'has_tank': counts.get('TANK', 0) >= 1,
        'has_assassin': counts.get('ASSASSIN', 0) >= 1,
        'crit_carry': counts.get('CRIT', 0) >= 1,  # any crit builder, fed or not
    }
    return {'tags': tags, 'counts': counts, 'flags': flags, 'item_promotions': item_promotions}


def first_turret(ev):
    """(game_time, 'top outer') of the first turret to fall, or None."""
    for et, _killer, tid in sorted(ev.get('towers') or [], key=lambda t: t[0] or 0):
        st = parse_structure(tid)
        return et or 0, f'{st[1] or "?"} {st[2]}' if st else 'turret'
    return None


def compute_phase(game_time, players, ev=None):
    """Game phase label for the coach user message: 'early' / 'mid' / 'late'.
    Whichever threshold trips first wins (a fast-snowballing game can hit late
    before 25min). Avg level computed from `players` (Live API allPlayers).
    Laning ('early') ends the moment any turret falls: lanes swap and rotations start."""
    if ev and first_turret(ev) and game_time < 25 * 60:
        levels = [int(p.get('level') or 0) for p in (players or []) if p.get('level')]
        return 'late' if levels and sum(levels) / len(levels) >= 14 else 'mid'
    levels = [int(p.get('level') or 0) for p in (players or []) if p.get('level')]
    avg_level = (sum(levels) / len(levels)) if levels else 0
    if game_time >= 25 * 60 or avg_level >= 14:
        return 'late'
    if game_time >= 14 * 60 or avg_level >= 9:
        return 'mid'
    return 'early'


def compute_gold_lead(your_team, players, item_index):
    """Sum item gold per team. Returns (your_total, enemy_total). Live API
    doesn't expose enemy total gold — item gold is the better macro proxy
    anyway (gold already converted to power)."""
    if not item_index or not players or not your_team:
        return (0, 0)
    your_total = enemy_total = 0
    for p in players:
        team = p.get('team')
        if team not in ('ORDER', 'CHAOS'):
            continue
        team_total = 0
        for it in (p.get('items') or []):
            iid = (it or {}).get('itemID')
            if not iid or iid >= 200000:  # ARAM variants
                continue
            cost = (item_index.get(iid) or {}).get('cost') or 0
            team_total += cost
        if team == your_team:
            your_total += team_total
        else:
            enemy_total += team_total
    return (your_total, enemy_total)


def has_power_spike_items(items, item_index):
    """Return ordered list of POWER_SPIKE display names this enemy holds."""
    if not items or not item_index:
        return []
    out = []
    for it in items:
        iid = (it or {}).get('itemID')
        if not iid or iid >= 200000:
            continue
        name = (item_index.get(iid) or {}).get('name')
        if name and name in POWER_SPIKE_ITEMS:
            out.append(name)
    return out


def _enemy_item_gold(enemy, item_index):
    """Sum item costs for one enemy. Used by compute_priority_enemies."""
    if not item_index:
        return 0
    total = 0
    for it in (enemy.get('items') or []):
        iid = (it or {}).get('itemID')
        if not iid or iid >= 200000:
            continue
        total += (item_index.get(iid) or {}).get('cost') or 0
    return total


def compute_priority_enemies(me, enemies, item_index):
    """Return up to 3 enemies that matter most for build advice right now,
    each tagged with a role label. Order: lane opponent first (by position
    match against `me`), then top-by-item-gold carries.

    Stable secondary sort by normalized champion name to prevent priority
    flip-flop between consecutive coach calls when item-gold ties.

    ARAM / no-position degradation: if `me.position` is empty, returns top 3
    by item gold."""
    if not enemies:
        return []
    my_pos = (me or {}).get('position') or ''
    decorated = []
    for e in enemies:
        gold = _enemy_item_gold(e, item_index)
        norm = normalize(e.get('championName') or '')
        decorated.append((gold, norm, e))
    decorated.sort(key=lambda t: (-t[0], t[1]))

    out = []
    laner = None
    if my_pos:
        for _g, _n, e in decorated:
            if (e.get('position') or '') == my_pos:
                laner = e
                break
    if laner is not None:
        out.append((_role_label(laner, my_pos, is_laner=True), laner))

    seen_ids = {id(laner)} if laner is not None else set()
    for _g, _n, e in decorated:
        if id(e) in seen_ids:
            continue
        out.append((_role_label(e, my_pos, is_laner=False), e))
        seen_ids.add(id(e))
        if len(out) >= 3:
            break
    return out


def _role_label(enemy, my_pos, is_laner):
    """Short tag for the priority-enemies list. Examples: 'your top laner',
    'mid carry', 'jung carry', 'bot carry'. Falls back to 'top carry' shape
    when position is missing."""
    pos = (enemy.get('position') or '').upper()
    pos_word = {'TOP': 'top', 'JUNGLE': 'jung', 'MIDDLE': 'mid',
                'BOTTOM': 'bot', 'UTILITY': 'sup'}.get(pos, pos.lower() or 'enemy')
    if is_laner:
        my_word = {'TOP': 'top', 'JUNGLE': 'jung', 'MIDDLE': 'mid',
                   'BOTTOM': 'bot', 'UTILITY': 'sup'}.get(my_pos.upper(), 'lane')
        return f'your {my_word} laner'
    return f'{pos_word} carry'


def compute_build_council(priority_enemies, item_index, swap_rules, player_class, item_pool=None,
                          gated_items=None):
    """For each priority enemy, return structured threat + counter-item picks.
    `swap_rules` is the list of (new_item, old_item, condition) from
    _parse_situational_swaps. `player_class` is from _player_class(player_champ).

    Each entry: {enemy, role, threats, spike_items, counters}. Counters are
    picked from COUNTER_ITEMS_BY_TAG filtered by player_class, then source-
    tagged 'swap_rule' if the item also appears as a new_item in swap_rules
    (pre-vetted for build coherence by the player), else 'extension'.

    Up to 2 counters per enemy. Swap-rule counters always rank first.
    Counters outside `item_pool` (the champ's build.md pool) are skipped, so
    "Do NOT buy" items like Frozen Heart on Mundo never get offered. `gated_items`
    (normalized) are swap-rule items whose comp condition filter_swaps rejected —
    skipped too, or Mercury's comes back as a generic HARD-CC counter.
    Returns [] when item_index is unavailable."""
    if not priority_enemies or not item_index:
        return []
    name_to_id = _build_name_to_id(item_index)
    pool_ids = {resolve_item_id(n, name_to_id) for n in (item_pool or ())} - {None}
    swap_item_norms = set()
    for new_item, _old, _cond in (swap_rules or []):
        swap_item_norms.add(normalize(new_item))

    council = []
    for role_label, enemy in priority_enemies:
        cname = enemy.get('championName') or ''
        threats = enemy_threat_tags(enemy)
        kind = classify_enemy(cname, enemy.get('items') or [], item_index)
        if kind in ('AP', 'AD'):
            threats.append(f'{kind}-DAMAGE')
        spike_items = has_power_spike_items(enemy.get('items') or [], item_index)

        seen_norms = set()
        candidates = []  # list of (priority, source, item_name, cost, reason)
        for tag in threats:
            for item_name, applies_to, reason in (COUNTER_ITEMS_BY_TAG.get(tag) or COUNTER_ITEMS_BY_DAMAGE.get(tag) or []):
                if applies_to != 'all' and applies_to != player_class:
                    continue
                norm = normalize(item_name)
                if norm in seen_norms or norm in (gated_items or ()):
                    continue
                seen_norms.add(norm)
                iid = resolve_item_id(item_name, name_to_id)
                if iid is None or (pool_ids and iid not in pool_ids):
                    continue
                info = item_index.get(iid) or {}
                resolved_name = info.get('name', item_name)
                cost = info.get('cost') or 0
                source = 'swap_rule' if normalize(resolved_name) in swap_item_norms else 'extension'
                priority = 0 if source == 'swap_rule' else 1
                candidates.append((priority, source, resolved_name, cost, reason))

        candidates.sort(key=lambda t: (t[0], t[2]))
        chosen = candidates[:2]
        council.append({
            'enemy': cname,
            'role': role_label,
            'threats': threats,
            'spike_items': spike_items,
            'counters': [{'item': n, 'cost': c, 'source': s, 'reason': r}
                         for _p, s, n, c, r in chosen],
        })
    return council


_SWAP_LINE_RE = re.compile(r'^\s*-\s*(.+?)\s+over\s+(.+?)\s+[—–-]+\s+(.+)$')

# Section-name prefixes whose items are allowed in live_build.
# Prefix matching handles variations: "build paths" vs "build" (CLASS_TEMPLATES),
# "situational item swaps (quick reference)" suffix (Sivir), etc.
# "Do NOT buy" and non-item sections are intentionally absent.
_BUILD_POOL_PREFIXES = (
    'build',                   # covers "build paths", "build" (CLASS_TEMPLATES)
    'situational item swaps',  # covers exact + "(quick reference)" suffix
    'boots',                   # covers "boots options" and variants
    'last items',              # covers "last items / situational" and variants
)


def _parse_build_item_pool(text):
    """Extract item names from approved build.md sections.
    Returns a set of display-name strings for use in validate_on_build_guide."""
    pool = set()
    current_section = None
    for line in text.splitlines():
        if line.startswith('## '):
            current_section = line[3:].strip().lower()
            continue
        if not current_section or not any(current_section.startswith(p) for p in _BUILD_POOL_PREFIXES):
            continue
        line = line.strip()
        # Numbered list entry: "1. Item Name" or "1. Item Name (note)"
        m = re.match(r'^\d+\.\s+([A-Z][^(\n]+?)(?:\s*\(|\s*$)', line)
        if m:
            pool.add(m.group(1).strip())
            continue
        # Swap line: "- New Item over Old Item — condition"
        m = re.match(r'^-\s+(.+?)\s+over\s+(.+?)(?:\s*[—–(]|\s*$)', line)
        if m:
            pool.add(m.group(1).strip())
            pool.add(m.group(2).strip())
            continue
        # Simple bullet: "- Item Name" or "- Item Name (note)"
        m = re.match(r"^-\s+([A-Z][A-Za-z'\s,:/]+?)(?:\s*\(|\s*—|\s*$)", line)
        if m:
            candidate = m.group(1).strip()
            if candidate:
                pool.add(candidate)
    return pool


def _parse_emax_champs(text):
    """Parse the E-max champion list from build.md's ## Skill order section.
    Returns a set of normalized champion names."""
    in_skill = False
    champs = set()
    for line in text.splitlines():
        if line.startswith('## '):
            in_skill = 'skill order' in line.lower()
            continue
        if not in_skill:
            continue
        m = re.search(r'e.max[^:]*:\s*(.+)', line, re.I)
        if not m:
            continue
        for part in m.group(1).split(','):
            part = re.sub(r'\(.*?\)', '', part)       # strip "(if proxying)" etc.
            part = part.split('.')[0]                  # drop trailing sentence e.g. ". Smolder: ..."
            part = re.sub(r'[*_`#]', '', part).strip()
            if ':' in part:                            # skip "Smolder: 3 points..."
                continue
            if part:
                champs.add(normalize(part))
    return champs


def validate_on_build_guide(live_build, pool_names, item_index):
    """Drop items from live_build whose IDs don't appear in the champion's build.md.
    Prevents the coach from recommending undocumented items (e.g. Frozen Heart on Mundo)."""
    if not pool_names or not item_index:
        return list(live_build or [])
    name_to_id = _build_name_to_id(item_index)
    pool_ids = {resolve_item_id(n, name_to_id) for n in pool_names}
    pool_ids.discard(None)
    if not pool_ids:
        return list(live_build or [])
    out = []
    for name in live_build or []:
        iid = resolve_item_id(name, name_to_id)
        if iid in pool_ids:
            out.append(name)
    return out


# Items that are mutually exclusive — if the first is present, drop the second.
# Thornmail and Frozen Heart both address attack-speed threats but Frozen Heart's
# build.md condition is "no healer warranting Thornmail"; they never coexist.
_ITEM_MUTEX = [
    ('Thornmail', 'Frozen Heart'),
    ('Frozen Heart', 'Thornmail'),
]

def _drop_conflicting_items(live_build):
    """Drop items that conflict with already-present higher-priority items."""
    lb = list(live_build or [])
    lb_lower = [x.lower() for x in lb]
    for keeper, drop in _ITEM_MUTEX:
        if keeper.lower() in lb_lower and drop.lower() in lb_lower:
            lb = [x for x in lb if x.lower() != drop.lower()]
            lb_lower = [x.lower() for x in lb]
    return lb


def _guard_frozen_heart_ap(live_build, committed_items, ap_count):
    """Reject newly-added Frozen Heart when AP threats are significant (ap_count >= 2).
    Frozen Heart has zero MR and its mana stat is wasted on most champs; the LLM
    over-triggers on attack-speed signals even when the comp has real AP coverage needs.
    If Frozen Heart was already in the committed path, leave it alone."""
    if ap_count < 2:
        return list(live_build or [])
    fh_norm = normalize('Frozen Heart')
    lb = list(live_build or [])
    lb_norms = [normalize(x) for x in lb]
    if fh_norm not in lb_norms:
        return lb
    committed_norms = {normalize(x) for x in (committed_items or [])}
    if fh_norm in committed_norms:
        return lb  # already committed — don't override
    # Newly added; restore the committed item at the same position
    fh_idx = lb_norms.index(fh_norm)
    committed_list = list(committed_items or [])
    if fh_idx < len(committed_list):
        lb[fh_idx] = committed_list[fh_idx]
    else:
        lb.pop(fh_idx)
    return lb


def enforce_swap_gates(live_build, gated_swaps, build_pick, my_items, item_index):
    """Swap-rule items whose comp condition filter_swaps rejected can't enter
    live_build — the coach put Mercury's into a full-AD build off a prose rule.
    Reverts to the item the rule replaces. Exempt: owned, or in the picked path."""
    lb = list(live_build or [])
    if not gated_swaps or not item_index:
        return lb
    name_to_id = _build_name_to_id(item_index)
    rid = lambda n: resolve_item_id(n, name_to_id)
    keep = {(i or {}).get('itemID') for i in (my_items or [])}
    path = build_path_summary(build_pick[1]).split(' · ') if build_pick else []
    keep |= {rid(n) for n in path}
    path_boots = next((n for n in path if normalize(n) in _BOOTS_NORMS), None)
    for new_item, old_item in gated_swaps:
        nid = rid(new_item)
        if nid is None or nid in keep:
            continue
        ids = [rid(n) for n in lb]
        if nid not in ids:
            continue
        i = ids.index(nid)
        if path_boots and normalize(old_item) in _BOOTS_NORMS:
            old_item = path_boots  # full-AD path's Steelcaps, not the rule's Swiftness
        if rid(old_item) in ids:
            lb.pop(i)
        else:
            lb[i] = old_item
    return lb


def allowed_playstyles(variants, enemies, game_time, item_index=None, latch=None):
    """Playstyle paths (heading has "coach's call") whose condition holds right now.
    Pure tank: an AD enemy is SNOWBALLING, or a % max-HP damage champ is in the game.
    Survival: an AD or assassin enemy is SNOWBALLING. Damage: nobody is SNOWBALLING and no
    % max-HP damage champ is in the game. Any other: someone is SNOWBALLING."""
    fed = [e for e in enemies if _enemy_threat_state(e, game_time, enemies, item_index, latch) == 'SNOWBALLING']
    fed_ad = any(classify_enemy(e.get('championName', ''), e.get('items') or [], item_index) == 'AD' for e in fed)
    fed_assassin = any('ASSASSIN' in enemy_threat_tags(e) for e in fed)
    max_hp = any(normalize(e.get('championName', '')) in _ANTI_WARMOGS_CHAMPS for e in enemies) \
        or pct_hp_item_holders(enemies) >= PCT_HP_HOLDERS_TO_BLOCK
    out = []
    for heading, body in variants or []:
        h = heading.lower()
        if "coach's call" not in h:
            continue
        if 'pure tank' in h:
            ok = fed_ad or max_hp
        elif 'survival' in h:
            ok = fed_ad or fed_assassin
        elif 'damage' in h:
            ok = not fed and not max_hp     # safe to trade resists for damage
        else:
            ok = bool(fed)
        if ok:
            out.append((heading, body))
    return out


def reference_path(live_build, build_pick, playstyles, item_index):
    """The path the coach's live_build is judged against: build_pick, or an
    unlocked playstyle path (allowed_playstyles) if live_build follows it more
    closely. Other build.md paths are not switchable — the coach drifted from
    Full AD into an all-tank build, and into Warmog's vs Gwen."""
    if not build_pick or not playstyles or not item_index or not live_build:
        return build_pick
    name_to_id = _build_name_to_id(item_index)
    ids = {resolve_item_id(n, name_to_id) for n in live_build} - {None}
    def score(v):
        return len(ids & {resolve_item_id(n, name_to_id) for n in build_path_summary(v[1]).split(' · ')})
    best = max(playstyles, key=score)
    return best if score(best) > score(build_pick) else build_pick


def enforce_swap_targets(live_build, swap_pairs, build_pick, my_items, item_index):
    """A swap item must replace the item its rule names. The coach put Randuin's
    (rule: over Jak'Sho) in Titanic's slot and kept Jak'Sho. If the rule's old item
    is still in live_build while a picked-path item is missing, the old item gives its
    slot back to the missing path item. The swap item keeps the coach's position —
    buying it earlier is fine. Owned items never move."""
    lb = list(live_build or [])
    if not swap_pairs or not build_pick or not item_index:
        return lb
    name_to_id = _build_name_to_id(item_index)
    rid = lambda n: resolve_item_id(n, name_to_id)
    owned = {(i or {}).get('itemID') for i in (my_items or [])}
    path = build_path_summary(build_pick[1]).split(' · ')
    path_ids = [rid(n) for n in path]
    for new_item, old_item in swap_pairs:
        ids = [rid(n) for n in lb]
        nid, oid = rid(new_item), rid(old_item)
        if None in (nid, oid) or nid in path_ids or nid not in ids or oid not in ids or oid in owned:
            continue
        if normalize(old_item) in _BOOTS_NORMS:
            continue  # boots are handled by strip_duplicate_boots
        # Path items legitimately gone: replaced by another off-path swap item in lb
        # (Thornmail is a path item in Standard meat, so it doesn't excuse Jak'Sho).
        swapped_out = {rid(o) for n, o in swap_pairs
                       if rid(n) in ids and rid(n) not in path_ids and (n, o) != (new_item, old_item)}
        missing = [(pi, n) for pi, (n, i) in enumerate(zip(path, path_ids))
                   if i is not None and i not in ids and i not in swapped_out and i not in owned
                   and normalize(n) not in _BOOTS_NORMS]
        if not missing:
            continue
        oi = ids.index(oid)
        lb[oi] = next((n for pi, n in missing if pi == oi), missing[0][1])
    return lb


def enforce_path_lock(live_build, swap_pairs, build_pick, my_items, item_index, offered_counters=()):
    """live_build may only differ from the reference path by owned items, swap
    rules, and counters this call's council offered for a fed/ahead enemy.
    - An offered counter displaces the LAST un-owned path item (it cut Titanic for
      Randuin's); it keeps the coach's position. No later slot left: counter goes.
    - Anything else off-path (Warmog's vs Gwen when the path skips it) reverts to
      the path item it pushed out (boots for boots)."""
    lb = list(live_build or [])
    if not build_pick or not item_index:
        return lb
    name_to_id = _build_name_to_id(item_index)
    rid = lambda n: resolve_item_id(n, name_to_id)
    owned = {(i or {}).get('itemID') for i in (my_items or [])}
    path = build_path_summary(build_pick[1]).split(' · ')
    path_ids = [rid(n) for n in path]
    swap_new = {rid(n) for n, _o in (swap_pairs or [])}
    offered = {normalize(n) for n in offered_counters}
    ids = [rid(n) for n in lb]
    swapped_out = {rid(o) for n, o in (swap_pairs or []) if rid(n) in ids and rid(n) not in path_ids}
    missing = [(pi, n) for pi, (n, i) in enumerate(zip(path, path_ids))
               if i is not None and i not in ids and i not in owned and i not in swapped_out]
    is_boots = lambda n: normalize(n) in _BOOTS_NORMS
    for k, (name, iid) in enumerate(zip(list(lb), list(ids))):
        if iid is None or iid in path_ids or iid in owned or iid in swap_new:
            continue
        pool = [m for m in missing if is_boots(m[1]) == is_boots(name)]
        if normalize(name) in offered and not is_boots(name):
            if not pool:
                continue
            pi, restore = pool[0]
            later = [(pj, i) for pj, i in enumerate(path_ids) if pj > pi and i in ids and i not in owned]
            if later:
                k = ids.index(max(later)[1])  # drop the last path item instead
            missing.remove((pi, restore))
            lb[k], ids[k] = restore, rid(restore)
        elif pool:
            missing.remove(pool[0])
            lb[k], ids[k] = pool[0][1], rid(pool[0][1])
        else:
            lb[k], ids[k] = None, None
    lb = [n for n in lb if n]
    # Refill slots other validators emptied (a gated swap popped with nowhere to go).
    for pi, name in missing:
        if len(lb) >= len(path):
            break
        lb.insert(min(pi, len(lb)), name)
    return lb


UNDO_HOLD = 300  # s an item stays out after the coach drops it (no gate or comp change)


def guard_swap_undo(live_build, committed_items, dropped, game_time, gated_new, my_items, item_index):
    """The coach re-added an item it dropped under UNDO_HOLD ago: keep the committed
    item instead. DMP and Spirit Visage traded places 5 times in 6 minutes with no
    gate change. Allowed if the committed item it would push out is now gated
    (the gate really flipped). Owned items never move."""
    lb = list(live_build or [])
    if not committed_items or not dropped or not item_index:
        return lb
    name_to_id = _build_name_to_id(item_index)
    rid = lambda n: resolve_item_id(n, name_to_id)
    owned = {(i or {}).get('itemID') for i in (my_items or [])}
    gated = {normalize(n) for n in (gated_new or ())}
    is_boots = lambda n: normalize(n) in _BOOTS_NORMS
    ids = [rid(n) for n in lb]
    committed_ids = {rid(n) for n in committed_items}
    for k, name in enumerate(list(lb)):
        t = dropped.get(normalize(name))
        if t is None or game_time - t >= UNDO_HOLD or ids[k] in owned or ids[k] in committed_ids:
            continue
        missing = [(ci, n) for ci, n in enumerate(committed_items)
                   if rid(n) not in ids and is_boots(n) == is_boots(name) and normalize(n) not in gated]
        if not missing:
            continue
        restore = next((n for ci, n in missing if ci == k), missing[0][1])
        lb[k], ids[k] = restore, rid(restore)
    return lb


def keep_committed_order(live_build, committed_items, my_items, item_index):
    """Same items as committed_build in a new order: keep the committed order. Otherwise
    owned items keep their committed relative order. 25 logged "changes" were pure
    reorders (Heartsteel and Warmog's trading places after both were bought)."""
    lb = list(live_build or [])
    if not committed_items or not item_index:
        return lb
    if sorted(map(normalize, lb)) == sorted(map(normalize, committed_items)):
        return list(committed_items)
    name_to_id = _build_name_to_id(item_index)
    owned = {(i or {}).get('itemID') for i in (my_items or [])}
    rank = {normalize(n): r for r, n in enumerate(committed_items)}
    slots = [k for k, n in enumerate(lb)
             if resolve_item_id(n, name_to_id) in owned and normalize(n) in rank]
    ordered = sorted((lb[k] for k in slots), key=lambda n: rank[normalize(n)])
    for k, n in zip(slots, ordered):
        lb[k] = n
    return lb


def drop_rejected_item_bullets(bullets, proposed, final_build, my_items, item_index):
    """Drop bullets that name an item the validators removed from live_build.
    Otherwise the coach keeps saying (and TTS keeps speaking) "Frozen Heart is
    locked in" while the build panel never shows it."""
    if not bullets or not item_index:
        return list(bullets or [])
    name_to_id = _build_name_to_id(item_index)
    kept_ids = {resolve_item_id(n, name_to_id) for n in final_build}
    kept_ids |= {(i or {}).get('itemID') for i in (my_items or [])}
    rejected = set()
    for n in proposed:
        iid = resolve_item_id(n, name_to_id)
        if iid is not None and iid not in kept_ids:
            full = (item_index.get(iid) or {}).get('name') or n
            rejected.add(normalize(n))
            rejected.add(normalize(full))
            # Short forms the coach writes: "Randuin's" for Randuin's Omen, "Jak'Sho".
            first = full.split()[0] if full.split() else ''
            if "'" in first or len(first) >= 8:
                rejected.add(normalize(first))
    rejected.discard('')
    if not rejected:
        return list(bullets)
    return [b for b in bullets if not any(r in normalize(b) for r in rejected)]


def _parse_situational_swaps(text):
    """Parse '## Situational item swaps' lines into (new_item, old_item, condition) triples."""
    swaps, in_swaps = [], False
    for line in text.splitlines():
        if line.startswith('## '):
            in_swaps = 'situational item swap' in line.lower()
            continue
        if not in_swaps:
            continue
        m = _SWAP_LINE_RE.match(line)
        if m:
            swaps.append((m.group(1).strip(), m.group(2).strip(), m.group(3).strip()))
    return swaps


def parse_swap_rules(build_path):
    """Read situational swap triples from a champion's build.md path. Used by
    load_champ_data so the coach user message can surface the player champ's
    own swap rules without re-parsing every render."""
    if not build_path or not build_path.exists():
        return []
    return _parse_situational_swaps(build_path.read_text())


def _parse_playbook_section_text(text, header):
    """Text-based variant of parse_playbook_section. Used by both the path
    wrapper and the synthetic class-template flow."""
    target = (header or '').strip().lower()
    if not target or not text:
        return ''
    out, in_section = [], False
    for line in text.splitlines():
        if line.startswith('## '):
            if in_section:
                break
            in_section = line[3:].strip().lower() == target
            continue
        if in_section:
            out.append(line)
    return '\n'.join(out).strip()


def parse_playbook_section(playbook_path, header):
    """Return the body under '## <header>' up to the next '## ', stripped.
    Empty string if file missing or section absent. Header match is exact
    (case-insensitive) on the text after '## '."""
    if not playbook_path or not playbook_path.exists():
        return ''
    return _parse_playbook_section_text(playbook_path.read_text(), header)


def _swap_damage_label(condition):
    """Map a swap condition string to the damage profile it applies to, or None."""
    c = condition.lower()
    if re.search(r'\bheavy (ad|crit)\b|full ad', c):
        return 'AD'
    if re.search(r'\b(heavy|full) ap\b', c):
        return 'AP'
    return None


def _parse_build_variants_text(text):
    """Text-based variant of parse_build_variants. Used by both the path
    wrapper and the synthetic class-template flow."""
    variants = []
    in_build_section = False
    current_heading = None
    current_body = []

    def flush():
        # Prose subsections under a "build" header (Sivir's "Yun Tal first") aren't paths.
        if current_heading and any(re.match(r'\s*(\d+\.|-)\s+\S', l) for l in current_body):
            variants.append((current_heading, '\n'.join(current_body).strip()))

    for line in text.splitlines():
        if line.startswith('## '):
            flush()
            current_heading, current_body = None, []
            section = line[3:].strip().lower()
            in_build_section = 'build' in section or 'example' in section
        elif line.startswith('### ') and in_build_section:
            flush()
            current_heading = line[4:].strip()
            current_body = []
        elif current_heading is not None:
            current_body.append(line)
    flush()

    swaps = _parse_situational_swaps(text)
    if swaps:
        std_body = next((b for h, b in variants if classify_variant(h) == 'Standard'), None)
        if std_body:
            for label in ('AD', 'AP'):
                if not any(classify_variant(h) == label for h, b in variants):
                    body = std_body
                    for new_item, old_item, cond in swaps:
                        if _swap_damage_label(cond) == label:
                            body = body.replace(old_item, new_item)
                    if body != std_body:
                        variants.append((f'vs Heavy {label} (auto)', body))

    return variants


def parse_build_variants(md_path):
    """Find ### sections under any ## that mentions 'build' or 'example'.
    Returns list of (heading, body). Synthesizes AD/AP variants from the
    '## Situational item swaps' section when no explicit variant exists."""
    return _parse_build_variants_text(md_path.read_text())


def _synthesize_class_cdata(class_name):
    """Build a cdata dict from the in-code class template (used when the
    player picks a non-curated champ). Same shape as load_champ_data returns
    for a curated folder; matchups dict is empty."""
    template = CLASS_TEMPLATES.get(class_name) or CLASS_TEMPLATES['bruiser']
    build_md = template['build_md']
    playbook_md = template['playbook_md']
    return {
        'matchups': {},
        'build_variants': _parse_build_variants_text(build_md),
        'swaps': _parse_situational_swaps(build_md),
        'win_conditions': _parse_playbook_section_text(playbook_md, 'Win conditions'),
        'side_selection': _parse_playbook_section_text(playbook_md, 'Side selection'),
    }


def classify_variant(heading):
    h = heading.lower()
    if re.search(r'\b(heavy|full|vs|stacked)\s+(ap|magic|mr)\b', h) or 'magic damage' in h:
        return 'AP'
    if re.search(r'\b(heavy|full|vs|stacked)\s+(ad|armor)\b', h) or 'physical damage' in h:
        return 'AD'
    if re.search(r'\b(standard|core|current)\b', h):
        return 'Standard'
    return None  # split push, jungle, etc. — never auto-picked


def laner_build_tag(matchup_entry):
    """Return the 'Build: <tag>' value from a matchup entry body, or None.
    Lets matchup notes flag which build variant to prefer for a specific laner.
    E.g. a line 'Build: no-warmogs' in the Nasus note selects ### No Warmog's."""
    if not matchup_entry:
        return None
    _, body, _ = matchup_entry
    for line in (body or '').splitlines():
        m = re.match(r'^\s*build:\s*(.+)$', line, re.IGNORECASE)
        if m:
            return m.group(1).strip().lower()
    return None


def pick_build_variant(variants, profile_kind, preferred_tag=None, ap_count=0, ad_count=0, has_healer=False, no_warmogs=False, ap_assassin=False, tank_count=0):
    """Match comp profile to a build.md variant. preferred_tag (from a matchup
    note 'Build:' line) is tried first; falls back to damage profile, then Standard.

    Shortcuts (applied before the generic profile match):
    - no_warmogs (heavy CC or % max-HP damage enemy): prefer a Standard path that
      omits Warmog's — Warmog's regen is unreliable when you can't escape to recover.
    - 3+ AP with significant AD (Standard profile): prefer a non-AD/non-Standard path
      that provides MR. When a healer is also present, additionally require grievous wounds.
    - 2 AP (tanks not counted) including an AP assassin: prefer a 'mixed' path with MR —
      the go-to path has no MR until slot 6, too late vs Fizz/Kat/LeBlanc burst.
    - 2+ tanks (unless the comp is heavy AP): prefer a 'vs Tanks' path if the champ has one.
      ('Pure tank' on Mundo is a playstyle, never auto-picked — classify_variant returns None.)"""
    if preferred_tag:
        tag_norm = normalize(preferred_tag)
        for heading, body in variants:
            if tag_norm in normalize(heading):
                # Don't let a laner AD tag override a comp with 3+ AP enemies
                if classify_variant(heading) == 'AD' and ap_count >= 3:
                    break
                return heading, body
    if tank_count >= 2 and profile_kind != 'AP':
        for heading, body in variants:
            if 'vs tanks' in heading.lower():
                return heading, body
    if profile_kind == 'Standard' and no_warmogs:
        if ap_count >= 3:
            # AP-heavy + Warmog's-bad laner: an AP-classified path with MR and no Warmog's first (Shen's
            # 'Heavy magic damage' is built for exactly this comp; with item-aware blockers this rule fires
            # in most late games and used to skip it), then a Standard variant with MR and no Warmog's.
            for ap_only in ((True, False) if ad_count <= 2 else (False,)):
                for heading, body in variants:
                    b_norm = normalize(body)
                    cv = classify_variant(heading)
                    if ap_only and (cv != 'AP' or 'hollowradiance' in b_norm):
                        continue
                    if (not ap_only and cv != 'Standard') or 'warmog' in b_norm:
                        continue
                    if any(n in b_norm for n in _MR_PIVOT_NORMS):
                        return heading, body
        for heading, body in variants:
            if classify_variant(heading) == 'Standard' and 'warmog' not in normalize(body):
                return heading, body
    if profile_kind == 'Standard' and 2 <= ap_count < 3 and ap_assassin:
        for heading, body in variants:
            b_norm = normalize(body)
            if ('mixed' in heading.lower() and 'hollowradiance' not in b_norm
                    and any(n in b_norm for n in _MR_PIVOT_NORMS)):
                return heading, body
    if profile_kind == 'Standard' and ap_count >= 3 and ad_count <= 2:
        # Two-pass: prefer explicitly AP-classified paths first, then fall back to
        # unclassified paths. This stops "Warmog's mixed AP + Thornmail" from winning
        # over "Full AP" / "Heavy magic damage" when there are 3 AP sources but no healer.
        # Trigger when AD ≤ 2 (covers 3 AP + 2 AD comps, not just full-AP ones).
        for ap_only in (True, False):
            for heading, body in variants:
                cv = classify_variant(heading)
                if ap_only and cv != 'AP':
                    continue
                if not ap_only and cv in ('AD', 'Standard', 'AP'):
                    continue
                b_norm = normalize(body)
                # Hollow Radiance is build.md "full-AP team only" — skip for Standard comps
                if ap_only and 'hollowradiance' in b_norm:
                    continue
                has_mr = any(n in b_norm for n in _MR_PIVOT_NORMS)
                has_gw = any(n in b_norm for n in _GRIEVOUS_NORMS)
                if has_mr and (has_gw or not has_healer):
                    return heading, body
    for heading, body in variants:
        if classify_variant(heading) == profile_kind:
            # Hollow Radiance paths are full-AP only — skip when a real AD threat exists
            # (e.g. Akali/Ekko/Neeko + Yone reads 'AP' but Yone still needs armor later).
            if profile_kind == 'AP' and ad_count >= 1 and 'hollowradiance' in normalize(body):
                continue
            return heading, body
    if profile_kind != 'Standard':
        for heading, body in variants:
            if classify_variant(heading) == 'Standard':
                return heading, body
    return None


def build_path_summary(body, max_items=10):
    """Extract a one-line ' · '-separated build path from a variant body."""
    lines = [l for l in body.splitlines() if l.strip() and not l.lstrip().startswith('>')]
    if not lines:
        return ''
    first = lines[0].strip()
    if '·' in first:
        return first
    items = []
    for line in lines:
        m = re.match(r'^\s*\d+\.\s*(.+)$', line)
        if m:
            items.append(m.group(1).strip())
            if len(items) >= max_items:
                break
        elif items:
            break
    if items:
        return ' · '.join(items)
    return first[:120]


# ─── champion ID → name index (CommunityDragon) ─────────────────────────────

CHAMPION_INDEX_URL = 'https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/default/v1/champion-summary.json'
ITEMS_INDEX_URL = 'https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/default/v1/items.json'
DDRAGON_VERSIONS_URL = 'https://ddragon.leagueoflegends.com/api/versions.json'
META_FILENAME = 'meta.json'


def _cdragon_get(url):
    req = urllib.request.Request(
        url,
        headers={'User-Agent': 'Mozilla/5.0 (compatible; leeg/1.0)'},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read())


CDRAGON_ASSET_BASE = 'https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/default/'


def cdragon_asset_url(icon_path):
    """'/lol-game-data/assets/ASSETS/Items/Icons2D/X.png' -> CDragon raw URL (lowercased)."""
    if not icon_path:
        return ''
    rel = icon_path.split('/lol-game-data/assets/', 1)[-1].lstrip('/')
    return CDRAGON_ASSET_BASE + rel.lower()


def fetch_champion_index():
    """Returns ({id: display_name}, [alias, ...]). Empty pair on failure.
    Filters out Doom Bot event entries and mode copies (Jade_Annie etc., id >= 60000)
    so they never surface in champ select or the unclassified-champ audit."""
    try:
        data = _cdragon_get(CHAMPION_INDEX_URL)
        names, aliases = {}, []
        for c in data:
            cid = c.get('id', -1)
            if cid <= 0 or cid >= 60000:
                continue
            name = c.get('name', f'#{cid}')
            if name.startswith('Doom Bot'):
                continue
            names[cid] = name
            alias = c.get('alias')
            if alias:
                aliases.append(alias)
        return names, aliases
    except Exception:
        return {}, []


def classify_item(categories):
    """Return 'AP' | 'AD' | 'Tank' | 'Other' for an item by its categories list.
    Priority: explicit damage tags first (SpellDamage > Damage > Crit/ArmorPen),
    then AS as AD-aligned (Wit's End/Nashor's are rare), then tank stats."""
    cats = set(categories or [])
    if 'SpellDamage' in cats or 'MagicPenetration' in cats:
        return 'AP'
    if 'Damage' in cats or 'CriticalStrike' in cats or 'ArmorPenetration' in cats:
        return 'AD'
    if 'AttackSpeed' in cats:
        return 'AD'
    if cats & {'Health', 'Armor', 'SpellBlock', 'HealthRegen'}:
        return 'Tank'
    return 'Other'


def _clean_build_name(name):
    """Strip markdown and parentheticals from a build.md item entry."""
    if not name:
        return ''
    name = re.sub(r'\*+', '', name)
    name = re.sub(r'\s*\([^)]*\)\s*', ' ', name)
    return name.strip()




# Starter / consumable items that should NEVER occupy a slot in live_build.
# Match by normalized name so casing/punctuation/possessives don't matter.
_STARTER_ITEM_NAMES = {
    "doransshield", "doransblade", "doransring", "doransbow", "doranshelm",
    "cull", "spellthiefsedge", "relicshield", "steelshoulderguards",
    "spectralsickle", "tearofthegoddess", "darkseal",
    "healthpotion", "refillablepotion", "corruptingpotion",
    "stealthward", "oraclelens", "controlward", "wardingtotem",
    "slightlymagicalfootwear", "boots",
    # support quest line before the final upgrade, jungle pets, consumables
    "worldatlas", "runiccompass", "bountyofworlds",
    "scorchclawpup", "gustwalkerhatchling", "mosstomperseedling",
    "totalbiscuitofeverlastingwill", "elixirofiron", "elixirofsorcery", "elixirofwrath",
}


def _build_name_to_id(item_index):
    """Map normalized item name -> id for non-ARAM items."""
    out = {}
    if not item_index:
        return out
    for iid, info in item_index.items():
        if iid >= 200000:
            continue
        n = normalize(info.get('name', ''))
        if n and n not in out:
            out[n] = iid
    return out


def resolve_item_id(name, name_to_id):
    """Resolve a free-form item name to its canonical item id. Tries exact
    normalized match, then prefix match, then substring match. Returns None
    if no unambiguous match.
    Handles e.g. 'Jak\\'Sho' (build.md short form) -> Jak\\'Sho, The Protean."""
    n = normalize(_clean_build_name(name) or name)
    if not n or not name_to_id:
        return None
    if n in name_to_id:
        return name_to_id[n]
    pref = [iid for k, iid in name_to_id.items() if k.startswith(n) or n.startswith(k)]
    if len(set(pref)) == 1:
        return pref[0]
    sub = [iid for k, iid in name_to_id.items() if n in k or k in n]
    if len(set(sub)) == 1:
        return sub[0]
    return None


def validate_item_names(item_names, item_index):
    """Drop any name that doesn't resolve to a real item in item_index.
    Stops hallucinated items from reaching live_build."""
    if not item_index:
        return list(item_names or [])
    name_to_id = _build_name_to_id(item_index)
    out = []
    for name in item_names or []:
        if resolve_item_id(name, name_to_id) is not None:
            out.append(name)
    return out


def compute_build_diverged(live_build, build_pick, my_items, item_index=None):
    """Returns True if live_build's un-owned tail differs from the rule-based
    default's un-owned tail. Comparison is by item ID when item_index is
    provided so 'Jak\\'Sho' and 'Jak\\'Sho, The Protean' compare equal.
    Owned items are removed from both sides first so 'owned pulled to front'
    doesn't register as divergence."""
    if not build_pick or not live_build:
        return False
    _heading, body = build_pick
    summary = build_path_summary(body)
    default_names = [n.strip() for n in summary.split('·') if n.strip()]

    name_to_id = _build_name_to_id(item_index) if item_index else {}
    owned_ids = {it.get('itemID') for it in (my_items or []) if it and it.get('itemID')}

    def to_keys(items):
        keys = []
        for raw in items:
            cleaned = _clean_build_name(raw) or raw
            if not cleaned:
                continue
            iid = resolve_item_id(cleaned, name_to_id) if name_to_id else None
            key = iid if iid is not None else normalize(cleaned)
            if key in owned_ids:
                continue
            # Also skip if key is the normalized name of an owned item (when
            # we couldn't resolve to an id, fall back to name comparison).
            keys.append(key)
        return keys

    return to_keys(live_build) != to_keys(default_names)


_BUY_VERBS = ('BACK', 'RECALL', 'BUY', 'FINISH', 'RUSH', 'GET')


GLANCE_MAX_WORDS = 12


def clean_glance(text, current_gold, item_index, my_items):
    """The coach's one-glance action line: one sentence, <= GLANCE_MAX_WORDS words, same
    affordability rewrite as the bullets. Over-long lines are dropped (the page falls
    back to the bullet) rather than cut mid-thought."""
    t = re.sub(r'\s+', ' ', (text or '').strip())
    if not t or len(t.split()) > GLANCE_MAX_WORDS:
        return ''
    return affordability_postcheck([t], current_gold, item_index, my_items)[0]


def affordability_postcheck(bullets, current_gold, item_index, my_items=None):
    """Server-side enforcement of the affordability rule. For each bullet that
    uses a BACK/BUY-class verb and names an item whose cheapest component cost
    exceeds current_gold, replace the verb with FARM and append the shortfall.
    Stops the LLM from telling the user to BACK at 300g."""
    if not item_index or not bullets:
        return list(bullets or [])
    name_to_id = _build_name_to_id(item_index)
    sorted_keys = sorted(name_to_id.keys(), key=len, reverse=True)
    out = []
    for b in bullets:
        # Only treat as a buy intent if the verb is near the start of the
        # bullet (first 3 words). Avoids rewriting incidental uses like
        # "stay alive — back off the wave" or "GET behind tower".
        head = ' '.join(b.split()[:3])
        verb_match = None
        for v in _BUY_VERBS:
            m = re.search(rf'\b{v}\b', head, flags=re.IGNORECASE)
            if m and (verb_match is None or m.start() < verb_match.start()):
                verb_match = m
        if not verb_match:
            out.append(b)
            continue
        # Re-find against the full bullet so substitution targets the right span.
        verb_match = re.search(rf'\b{verb_match.group(0)}\b', b, flags=re.IGNORECASE)
        # Find the EARLIEST item name appearing after the verb. That's the
        # target the user is being told to back/buy/finish for.
        remainder_norm = re.sub(r'[^a-z0-9]', '', b[verb_match.end():].lower())
        target_id = None
        target_pos = len(remainder_norm) + 1
        for nm in sorted_keys:
            if len(nm) < 5 or nm in _STARTER_ITEM_NAMES:
                continue
            pos = remainder_norm.find(nm)
            if pos == -1 or pos >= target_pos:
                continue
            target_pos = pos
            target_id = name_to_id[nm]
        if target_id is None:
            out.append(b)
            continue
        info = item_index.get(target_id) or {}
        # Gold left after owned parts: Chain Vest + 1900g can finish Randuin's.
        target_cost = item_remaining_cost(target_id, owned_item_counter(my_items), item_index)[0]
        target_name = info.get('name', '?')
        if target_cost <= 0 or current_gold >= target_cost:
            out.append(b)
            continue
        shortfall = target_cost - current_gold
        verb_hit = verb_match.group(0)
        rewritten = re.sub(rf'\b{verb_hit}\b', 'FARM', b, count=1)
        rewritten = re.sub(r'\b[Nn]ow\b\s*[—–-]?\s*', '', rewritten, count=1).strip()
        rewritten = re.sub(r'\s{2,}', ' ', rewritten).strip(' ,—–-')
        # Skip the trailing "farm toward X" suffix when X is already named in
        # the rewritten bullet — the LLM often emits "BACK and finish Boots..."
        # with multiple buy verbs, and appending the suffix produces the
        # contradictory "FARM and finish Boots ... farm toward Boots".
        if target_name.lower() in rewritten.lower():
            out.append(rewritten)
        else:
            out.append(f'{rewritten}, farm toward {target_name}')
    return out


def strip_components(item_names, item_index):
    """Remove component items from live_build when their parent item is also in the build.
    Also deduplicates. Prevents the LLM from filling build slots with intermediate components."""
    if not item_index or not item_names:
        return item_names
    name_to_id = {}
    for iid, info in item_index.items():
        n = normalize(info.get('name', ''))
        if n and n not in name_to_id:
            name_to_id[n] = iid
    build_ids = set()
    for name in item_names:
        iid = resolve_item_id(name, name_to_id)
        if iid:
            build_ids.add(iid)
    out = []
    seen_ids = set()
    for name in item_names:
        iid = resolve_item_id(name, name_to_id)
        if iid:
            if iid in seen_ids:
                continue
            seen_ids.add(iid)
            info = item_index.get(iid) or {}
            into_ids = info.get('into') or []
            if any(pid in build_ids for pid in into_ids):
                continue  # component of a planned item — skip
        out.append(name)
    return out


def strip_starters(item_names):
    """Drop starter/consumable items from a live_build list. The LLM sometimes
    pulls owned starters into live_build and bumps a core item out; this is the
    deterministic backstop."""
    out = []
    for name in item_names or []:
        if normalize(_clean_build_name(name) or name) in _STARTER_ITEM_NAMES:
            continue
        out.append(name)
    return out


_BOOTS_NORMS = {
    normalize(n) for n in [
        'Boots of Swiftness', 'Plated Steelcaps', "Mercury's Treads",
        'Ionian Boots of Lucidity', "Sorcerer's Shoes", "Berserker's Greaves",
        'Ghostcrawlers', 'Gluttonous Greaves',
        # tier-3 upgrades
        'Armored Advance', 'Chainlaced Crushers', 'Crimson Lucidity', 'Gunmetal Greaves',
        'Immortal Path', "Spellslinger's Shoes", 'Swiftmarch',
    ]
}

_MR_PIVOT_NORMS = {normalize(n) for n in [
    'Hollow Radiance', 'Spirit Visage', 'Force of Nature',
    'Unending Despair', 'Kaenic Rookern',
]}
_GRIEVOUS_NORMS = {normalize(n) for n in [
    'Thornmail', 'Chempunk Chainsword', 'Mortal Reminder', 'Bramble Vest',
    "Executioner's Calling",
]}
# Crit items and components — used to confirm a CRIT-tagged enemy is actually
# building crit rather than on-hit. Randuin's only fires when at least one
# CRIT-tagged enemy has one of these in their inventory.
_CRIT_ITEM_NORMS = {normalize(n) for n in [
    # Kraken Slayer / Statikk Shiv are on-hit, not crit, since 2025.
    'Infinity Edge', 'Navori Flickerblade', 'Phantom Dancer', 'Rapid Firecannon',
    'Stormrazor', 'The Collector', 'Yun Tal Wildarrows', 'Essence Reaver',
    "Runaan's Hurricane", 'Immortal Shieldbow', 'Fiendhunter Bolts', 'Hexoptics C44',
    "Lord Dominik's Regards", 'Mortal Reminder', 'Cloak of Agility', 'Zeal',
]}
_CRIT_COMPONENT_NORMS = {normalize(n) for n in ['Cloak of Agility', 'Zeal']}


_AS_ITEM_NORMS = {normalize(n) for n in [
    'Phantom Dancer', "Guinsoo's Rageblade", 'Blade of The Ruined King', "Nashor's Tooth",
    "Wit's End", 'Terminus', 'Kraken Slayer', 'Rapid Firecannon', "Runaan's Hurricane",
    'Statikk Shiv', 'Navori Flickerblade', 'Yun Tal Wildarrows', 'Stridebreaker',
]}
_LETHALITY_ITEM_NORMS = {normalize(n) for n in [
    "Youmuu's Ghostblade", 'Edge of Night', 'Profane Hydra', "Serpent's Fang", 'Hubris',
    'Umbral Glaive', 'Axiom Arc', 'The Collector', 'Voltaic Cyclosword', 'Bastionbreaker',
]}


# Items that deal % HP damage (the repo files them as such in COUNTER_ITEMS_BY_TAG['TANK'] and
# filter_swaps' Kraken comment). Common (15 to 26 champs hold one in the logs), so one holder
# means nothing. Measured on 91 logged games, blocked at game end (when Warmog's, the last item, is
# bought): names alone 21%, plus 2+ holders 53%, plus 3+ holders 34%. 3 keeps Warmog's primary.
PCT_HP_HOLDERS_TO_BLOCK = 3
PCT_HP_ITEM_NORMS = {normalize(n) for n in [
    "Liandry's Torment", "Lord Dominik's Regards", 'Blade of The Ruined King', 'Kraken Slayer',
]}


def _item_norms(enemy):
    return [normalize((it or {}).get('displayName', '')) for it in (enemy.get('items') or [])]


def pct_hp_item_holders(enemies):
    """How many enemies currently hold a % HP damage item (PCT_HP_ITEM_NORMS)."""
    return sum(1 for e in enemies if any(n in PCT_HP_ITEM_NORMS for n in _item_norms(e)))


def is_crit_builder(enemy):
    """CRIT-tagged champ with any crit item, or anyone with 2+ finished crit items.
    The tag list alone missed a crit Garen (IE + PD + Collector) — he's tagged TANK."""
    crit = [n for n in _item_norms(enemy) if n in _CRIT_ITEM_NORMS]
    if 'CRIT' in CHAMP_THREAT_TAGS.get(normalize(enemy.get('championName', '')), []):
        return bool(crit)
    return len([n for n in crit if n not in _CRIT_COMPONENT_NORMS]) >= 2


def enemy_threat_tags(enemy):
    """Champ archetype tags plus tags earned by items: CRIT (is_crit_builder),
    ATTACK-SPEED (2+ attack-speed items), ASSASSIN (2+ lethality items). Use this,
    not CHAMP_THREAT_TAGS, wherever the enemy dict is at hand."""
    tags = list(CHAMP_THREAT_TAGS.get(normalize(enemy.get('championName', ''))) or [])
    norms = _item_norms(enemy)
    if 'CRIT' not in tags and is_crit_builder(enemy):
        tags.append('CRIT')
    if 'ATTACK-SPEED' not in tags and sum(n in _AS_ITEM_NORMS for n in norms) >= 2:
        tags.append('ATTACK-SPEED')
    if 'ASSASSIN' not in tags and sum(n in _LETHALITY_ITEM_NORMS for n in norms) >= 2:
        tags.append('ASSASSIN')
    return tags
# Champs whose kit punishes HP stacking via % max-HP damage. Warmog's big HP spike
# is weaker against these — prefer Standard meat (no Warmog's) path.
_ANTI_WARMOGS_CHAMPS = set("camille fiora gwen irelia kogmaw urgot vayne".split())
# Champs whose CC commits you to a fight you cannot leave — even one is enough to
# make Warmog's regen unreliable. Distinct from HARD-CC (which includes Brand, Heimer
# etc. with skillshot/setup CCs that don't prevent disengaging).
_LOCKDOWN_CC_CHAMPS = set(
    "lissandra sejuani skarner zac".split()
)
def warmogs_blocked(enemies):
    """Warmog's regen is unreliable: an anti-Warmog's (% max-HP) or lockdown champion by name, or 3+
    enemies holding % HP damage items. Feeds pick_build_variant's no_warmogs for every champion."""
    names = {normalize(e.get('championName', '')) for e in enemies}
    return bool(names & (_ANTI_WARMOGS_CHAMPS | _LOCKDOWN_CC_CHAMPS)) or pct_hp_item_holders(enemies) >= PCT_HP_HOLDERS_TO_BLOCK


_REFUSAL_PHRASES = {
    "i don't have", "i do not have", "i cannot", "i can't",
    "doesn't appear to be", "does not appear to be",
    "not a champion", "not a character", "no information",
    "as of my knowledge", "i'm not aware", "i am not aware",
    "i apologize", "i'm sorry", "i am sorry",
}


def _is_valid_champ_notes(text):
    low = text.lower()
    if any(p in low for p in _REFUSAL_PHRASES) or note_is_stale_text(text):
        return False
    if '- q ' not in low and '- q(' not in low:
        return False
    if '- r ' not in low and '- r(' not in low:
        return False
    return True


def _is_valid_matchup_notes(text):
    low = text.lower()
    if any(p in low for p in _REFUSAL_PHRASES) or note_is_stale_text(text):
        return False
    bullets = [ln for ln in text.splitlines() if ln.strip().startswith('- ')]
    return len(bullets) >= 4


def strip_duplicate_boots(item_names):
    """If live_build contains more than one boots item, keep only the first one.
    Boots are a comp-based decision made at build time; a later LLM counter-swap
    should not silently override that choice."""
    seen_boots = False
    out = []
    for n in (item_names or []):
        if normalize(n) in _BOOTS_NORMS:
            if seen_boots:
                continue
            seen_boots = True
        out.append(n)
    return out


def keep_owned_boots(item_names, my_items):
    """Owned finished boots are the boots. A Pure tank path switch or a Steelcaps
    swap put Steelcaps on screen over bought Swiftness — that's 'sell your boots'."""
    owned = next((n for n in ((i or {}).get('displayName', '') for i in (my_items or []))
                  if normalize(n) in _BOOTS_NORMS), None)
    if not owned:
        return list(item_names or [])
    return [owned if normalize(n) in _BOOTS_NORMS else n for n in (item_names or [])]


def validate_counter_citation(live_build, committed_items, bullets, build_change_reason,
                               priority_enemy_names, player_class=None):
    """Server-side enforcement of the build-council citation rule. Two checks
    on each counter-item added to `live_build` that wasn't in `committed_items`:

    (1) Class match: if `player_class` is provided and the counter's
        applies_to_class set includes neither 'all' nor `player_class`, REJECT
        regardless of citation. Stops the LLM from adding e.g. Lord Dominik's
        to a tank Mundo build even when an enemy is named.
    (2) Citation: if class check passed (or `player_class` not supplied),
        `bullets + build_change_reason` must mention at least one priority-
        enemy display name. Otherwise REJECT.

    Rejection snaps live_build back to committed_items. Returns
    (validated_live_build, rejection_msg)."""
    if not live_build or not committed_items or not COUNTER_ITEM_NORMS:
        return (live_build, '')
    committed_norms = {normalize(n) for n in committed_items if n}
    added_counters = []
    for item in live_build:
        if not item:
            continue
        n = normalize(item)
        if n in COUNTER_ITEM_NORMS and n not in committed_norms:
            added_counters.append((item, n))
    if not added_counters:
        return (live_build, '')
    # Class-mismatch rejection (independent of citation).
    if player_class:
        for item, n in added_counters:
            classes = COUNTER_ITEM_CLASSES.get(n) or set()
            if 'all' in classes or player_class in classes:
                continue
            applicable = ', '.join(sorted(classes)) or 'unknown'
            return (
                list(committed_items),
                f'rejected wrong-class counter ({item} for {applicable} player; you are {player_class})',
            )
    # Citation rejection.
    blob = ' '.join(b for b in (bullets or []) if b) + ' ' + (build_change_reason or '')
    blob_lower = blob.lower()
    for name in priority_enemy_names or []:
        if name and name.lower() in blob_lower:
            return (live_build, '')
    return (
        list(committed_items),
        f'rejected ungrounded counter add ({", ".join(item for item, _ in added_counters)}) — no priority-enemy citation',
    )


# Items the coach commonly references for situational pivots. Build-path items
# are added dynamically per game. Components are pulled in transitively from
# item_index, so listing the parent here is enough.
COACH_REFERENCE_ITEMS = [
    "Bramble Vest", "Thornmail",
    "Plated Steelcaps", "Mercury's Treads", "Boots",
    "Spectre's Cowl", "Force of Nature", "Spirit Visage",
    "Hexdrinker", "Maw of Malmortius",
    "Executioner's Calling", "Mortal Reminder",
    "Oblivion Orb", "Morellonomicon",
    "Chempunk Chainsword",
    "Lord Dominik's Regards",
    "Frozen Heart",
    "Randuin's Omen",
    "Quicksilver Sash", "Mercurial Scimitar",
]


def format_item_reference(item_index, extra_names=None):
    """Return a list of authoritative '<name> (<cost>g) ← components' lines for
    the coach's reference items plus any extras (build path, owned items).
    Components referenced by parents are pulled in transitively so the model
    has component costs too."""
    if not item_index:
        return []
    name_to_id = {}
    for iid, info in item_index.items():
        if iid >= 200000:  # skip ARAM variants
            continue
        n = normalize(info.get('name', ''))
        if n and n not in name_to_id:
            name_to_id[n] = iid
    seen = set()
    pending = list(COACH_REFERENCE_ITEMS) + list(extra_names or [])
    while pending:
        nm = pending.pop()
        iid = name_to_id.get(normalize(_clean_build_name(nm) or nm))
        if not iid or iid in seen:
            continue
        seen.add(iid)
        info = item_index.get(iid) or {}
        for comp in info.get('from') or []:
            if comp not in seen:
                cinfo = item_index.get(comp) or {}
                cn = cinfo.get('name')
                if cn:
                    pending.append(cn)
    ordered = sorted(seen, key=lambda i: (item_index[i].get('cost') or 0))
    out = []
    for iid in ordered:
        info = item_index[iid]
        nm = info.get('name', '?')
        cost = info.get('cost', 0)
        comps = info.get('from') or []
        if comps:
            cs = []
            for c in comps:
                ci = item_index.get(c) or {}
                cs.append(f'{ci.get("name","?")} {ci.get("cost",0)}g')
            out.append(f'  {nm} ({cost}g) <= {" + ".join(cs)}')
        else:
            out.append(f'  {nm} ({cost}g, basic)')
    return out


_THREAT_TAG_ORDER = ('HEALING', 'HARD-CC', 'ATTACK-SPEED', 'TANK', 'ASSASSIN', 'CRIT')


def format_team_threats(threats):
    """Render the TEAM THREATS block from compute_team_threats output. Returns
    [] when no enemies were tagged so the caller can skip the block entirely."""
    if not threats or not threats.get('tags'):
        return []
    flags_active = [k.replace('_', '-') for k, v in (threats.get('flags') or {}).items() if v]
    out = []
    if flags_active:
        out.append('TEAM THREATS: ' + ' · '.join(flags_active))
    else:
        out.append('TEAM THREATS:')
    for tag in _THREAT_TAG_ORDER:
        names = (threats['tags'] or {}).get(tag)
        if names:
            out.append(f'  {tag} ({len(names)}): {", ".join(names)}')
    for champ, tag, item in threats.get('item_promotions') or []:
        out.append(f'  Item-amped: {champ} building {item} (still {tag.lower()} threat)')
    return out


def format_swap_rules(swaps):
    """Render the YOUR SWAP OPTIONS block from parse_swap_rules output."""
    if not swaps:
        return []
    out = ['YOUR SWAP OPTIONS (from build.md) — a swap removes the item it names and nothing else; you may buy the swap item earlier than that item\'s slot:']
    for new_item, old_item, condition in swaps:
        out.append(f'  {new_item} replaces {old_item} — {condition}')
    return out


def filter_swaps(swaps, enemies, ap, ad, player_pos='', game_time=0, item_index=None, latch=None):
    """Drop swap options whose comp condition isn't met by the current enemy team.

    player_pos: raw Live API position string ('TOP', 'BOTTOM', 'UTILITY', etc.).
    ADC/SUPPORT: Mercury's Treads needs heavy AP or 4+ hard CC (half the champ pool
    is tagged HARD-CC, so 1+ offered it ~97% of games and the coach always took it);
    Scimitar's QSS still fires on 1+ hard CC. Other roles need heavy AP AND 3+ hard
    CC for either — 2 CC fired every game on Mundo, whose passive blocks the first one.

    Performance-based build adjustments (fed carry mid-game) are left to the coach's
    own reasoning via THREAT ASSESSMENT and enemy KDA — not the filter's job.

    Thornmail over Warmog's Armor (Shen) is stricter than Thornmail over anything else:
    the guide wants it against champions that mostly use basic attacks, and any healer
    or attack-speed champ (one Volibear) opened the swap in 5 of 6 games, so the coach
    always dropped Warmog's. It needs 2+ basic-attack carriers (CRIT or ATTACK-SPEED, not
    AP on-hit), or one SNOWBALLING healer or basic-attack carrier.
    """
    enemy_tags = set()
    aa_carriers = 0
    fed_thorn_target = False
    crit_count = 0
    fed_crit = False
    fed_autoattacker = False
    hard_cc_count = count_hard_cc(enemies)
    for e in enemies:
        name = normalize(e.get('championName', ''))
        tags = enemy_threat_tags(e)
        enemy_tags.update(tags)
        fed = _enemy_threat_state(e, game_time, enemies, item_index, latch) == 'SNOWBALLING'
        if is_crit_builder(e):
            crit_count += 1
            fed_crit = fed_crit or fed
        # One fed AD auto-attacker justifies Steelcaps even when the comp isn't 3+ AD.
        # Not AP on-hit (Teemo, Kayle): armor boots do nothing vs their magic damage.
        if fed and ('CRIT' in tags or 'ATTACK-SPEED' in tags) and \
                classify_enemy(e.get('championName', ''), e.get('items') or [], item_index) != 'AP':
            fed_autoattacker = True
        is_aa = ('CRIT' in tags or 'ATTACK-SPEED' in tags) and \
            classify_enemy(e.get('championName', ''), e.get('items') or [], item_index) != 'AP'
        aa_carriers += is_aa
        if fed and (is_aa or 'HEALING' in tags):
            fed_thorn_target = True

    bot_role = player_pos in ('BOTTOM', 'UTILITY')

    # Randuin's threshold drops to 1 crit carrier if they have Kraken Slayer
    # (max-HP true damage makes even a single fed ADC warrant crit reduction).
    kraken_crit = any(
        'CRIT' in CHAMP_THREAT_TAGS.get(normalize(e.get('championName', '')), [])
        and any('kraken slayer' in (it.get('displayName') or '').lower() for it in (e.get('items') or []))
        for e in enemies
    )
    # Same for one SNOWBALLING crit builder (12/9 crit Garen in a 1-ADC comp).
    randuin_threshold = 1 if (kraken_crit or fed_crit) else 2

    result = []
    for new_item, old_item, condition in swaps:
        item_l = new_item.lower()
        if 'thornmail' in item_l or 'mortal reminder' in item_l:
            if 'warmog' in old_item.lower() and 'thornmail' in item_l:
                if aa_carriers >= 2 or fed_thorn_target:
                    result.append((new_item, old_item, condition))
            elif 'HEALING' in enemy_tags or 'ATTACK-SPEED' in enemy_tags:
                result.append((new_item, old_item, condition))
        elif 'randuin' in item_l:
            if crit_count >= randuin_threshold:
                result.append((new_item, old_item, condition))
        elif 'force of nature' in item_l:
            if ap >= 4:
                result.append((new_item, old_item, condition))
        elif 'plated steelcaps' in item_l:
            # Not for ADCs: Sivir's Steelcaps rule trades away Berserker's attack speed.
            if ad >= 3 or (fed_autoattacker and not bot_role):
                result.append((new_item, old_item, condition))
        elif 'unending despair' in item_l:
            result.append((new_item, old_item, condition))
        elif "mercury's treads" in item_l or 'mercurial scimitar' in item_l:
            bot_cc_min = 4 if "mercury's treads" in item_l else 1
            if (ap >= 3 or hard_cc_count >= bot_cc_min) if bot_role else (ap >= 3.5 and hard_cc_count >= 3):
                result.append((new_item, old_item, condition))
        elif 'maw of malmortius' in item_l:
            if ap >= 3 or has_ap_assassin(enemies):
                result.append((new_item, old_item, condition))
        else:
            result.append((new_item, old_item, condition))
    return result


def fetch_item_index():
    """Returns {itemID: {'damage', 'name', 'from', 'into', 'cost'}}. Empty dict on failure.
    'damage' is 'AP'|'AD'|'Tank'|'Other'. 'from'/'into' are component/parent item IDs.
    Used by classify_enemy() (damage profile) and format_item_reference() (coach prompt)."""
    try:
        data = _cdragon_get(ITEMS_INDEX_URL)
        index = {}
        for it in data:
            iid = it.get('id')
            if not iid:
                continue
            # Skip Arena/special-mode items (ID >= 200000) and items removed
            # from SR (inStore=False with no specialRecipe transform path).
            # Seraph's Embrace / Muramana have specialRecipe set — keep them.
            if iid >= 200000:
                continue
            if not it.get('inStore', True) and not it.get('specialRecipe', 0):
                continue
            cost = it.get('priceTotal')
            if cost is None:
                cost = (it.get('gold') or {}).get('total', 0)
            index[iid] = {
                'damage': classify_item(it.get('categories') or []),
                'name': it.get('name', f'#{iid}'),
                'from': [int(x) for x in (it.get('from') or []) if str(x).isdigit()],
                'into': [int(x) for x in (it.get('into') or []) if str(x).isdigit()],
                'cost': int(cost or 0),
                'icon': cdragon_asset_url(it.get('iconPath')),
            }
        return index
    except Exception:
        return {}


# ─── patch detection + per-champ metadata ───────────────────────────────────

def parse_patch(version_str):
    """'16.8.1' -> (16, 8). Year-style names (Mobafire's '26.09') map to the
    API's numbering: 26.9 == 16.9. Returns None if unparseable."""
    if not version_str:
        return None
    m = re.match(r'^(\d+)\.(\d+)', version_str)
    if not m:
        return None
    major = int(m.group(1))
    return (major - 10 if major >= 25 else major), int(m.group(2))


def fmt_patch(tup):
    return f'{tup[0]}.{tup[1]}' if tup else None


def fetch_current_patch():
    """Returns 'major.minor' string or None on failure."""
    try:
        with urllib.request.urlopen(DDRAGON_VERSIONS_URL, timeout=5) as resp:
            versions = json.loads(resp.read())
        if versions:
            return fmt_patch(parse_patch(versions[0]))
    except Exception:
        pass
    return None


def read_meta(champ_folder):
    p = LEEG_ROOT / champ_folder / META_FILENAME
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def write_meta(champ_folder, meta):
    p = LEEG_ROOT / champ_folder / META_FILENAME
    p.write_text(json.dumps(meta, indent=2) + '\n')


def patch_drift(reviewed_str, current_str):
    """Returns a human description of drift, or None if not behind / unknowable."""
    r, c = parse_patch(reviewed_str), parse_patch(current_str)
    if not r or not c or r >= c:
        return None
    if r[0] == c[0]:
        n = c[1] - r[1]
        return f'{n} patch{"es" if n > 1 else ""} behind ({reviewed_str} → {current_str})'
    return f'reviewed for {reviewed_str}, current is {current_str}'


# ─── Live Client Data API (in-game) ─────────────────────────────────────────

def fetch_game(hosts):
    for h in hosts:
        url = f'https://{h}:2999/liveclientdata/allgamedata'
        try:
            with urllib.request.urlopen(url, context=SSL_CTX, timeout=2) as resp:
                return json.loads(resp.read()), h
        except (URLError, ConnectionError, TimeoutError, json.JSONDecodeError):
            continue
    return None, None


def find_active_team(data):
    you = data.get('activePlayer') or {}
    your_name = you.get('summonerName') or you.get('riotId') or ''
    your_game_name = your_name.split('#', 1)[0] if your_name else ''
    players = data.get('allPlayers') or []

    active_champ = you.get('championName', '')
    me = None
    for p in players:
        if not your_name:
            break
        if your_name in (p.get('summonerName'), p.get('riotId')):
            me = p
            break
        if your_game_name and your_game_name == p.get('riotIdGameName'):
            me = p
            break

    # Validate the name-matched player is actually us by cross-checking championName.
    # A wrong match here inverts all team kill counts (your_kills ↔ enemy_kills).
    if me is not None and active_champ and me.get('championName') != active_champ:
        me = next((p for p in players if p.get('championName') == active_champ), me)

    your_team = me.get('team') if me else None
    your_champ = me.get('championName') if me else None
    # Deduplicate allPlayers by player identity first; the Live API occasionally
    # returns duplicate entries for the same player (same summonerName/riotId).
    seen_ids: set = set()
    unique_players = []
    for p in players:
        pid = p.get('summonerName') or p.get('riotId') or p.get('riotIdGameName') or p.get('championName')
        if pid and pid in seen_ids:
            continue
        if pid:
            seen_ids.add(pid)
        unique_players.append(p)
    enemies = (
        [p for p in unique_players if p.get('team') and p.get('team') != your_team]
        if your_team else []
    )
    # Stamp the authoritative game name (from activePlayer) onto me so event
    # matching always uses the current identity, not the old summonerName.
    if me is not None and your_game_name:
        me = dict(me)
        me['_you_name'] = your_game_name
    return your_champ, enemies, me


# ─── events, timers, tactical advice ────────────────────────────────────────

_last_spells = None


def _log_my_spells(me, game_time):
    """Log your summoner spells when they change: shows whether the Live API reports the
    top quest's Unleashed Teleport, and at what minute."""
    global _last_spells
    sp = (me or {}).get('summonerSpells') or {}
    names = tuple((sp.get(k) or {}).get('displayName', '') for k in ('summonerSpellOne', 'summonerSpellTwo'))
    if any(names) and names != _last_spells:
        _last_spells = names
        log.info('summoner spells: %s at %d:%02d', list(names), game_time // 60, game_time % 60)


_LOGGED_STRUCTURES = set()


def _log_structure(sid):
    """Log each structure ID once, parsed, so a format change shows in leeg.log."""
    if sid not in _LOGGED_STRUCTURES:
        _LOGGED_STRUCTURES.add(sid)
        log.info('structure: %s -> %s', sid, parse_structure(sid) or 'UNPARSED')


def parse_events(data):
    """Pull data.events.Events into a structured summary."""
    events = (data.get('events') or {}).get('Events') or []
    summary = {
        'drakes': [], 'barons': [], 'heralds': [], 'grubs': 0,
        'towers': [], 'inhibs': [], 'kills': [],
        'first_blood': None, 'aces': [], 'multi': [],
        'raw': events,
    }
    for e in events:
        name = e.get('EventName', '')
        et = float(e.get('EventTime', 0))
        if name == 'DragonKill':
            summary['drakes'].append((et, e.get('DragonType', '?'), e.get('KillerName', '?'), bool(e.get('Stolen'))))
        elif name == 'BaronKill':
            summary['barons'].append((et, e.get('KillerName', '?'), bool(e.get('Stolen'))))
        elif name == 'HeraldKill':
            summary['heralds'].append((et, e.get('KillerName', '?')))
        elif name in ('HordeKill', 'VoidGrubKill', 'VoidgrubsKill'):
            summary['grubs'] += 1
            summary.setdefault('grub_kills', []).append((et, e.get('KillerName', '?')))
        elif name == 'TurretKilled':
            summary['towers'].append((et, e.get('KillerName', '?'), e.get('TurretKilled', '?')))
            _log_structure(e.get('TurretKilled', '?'))
        elif name == 'InhibKilled':
            summary['inhibs'].append((et, e.get('KillerName', '?'), e.get('InhibKilled', '?')))
            _log_structure(e.get('InhibKilled', '?'))
        elif name == 'InhibRespawned':
            rid = e.get('InhibRespawned', '')
            if rid:
                summary['inhibs'] = [(t, k, i) for (t, k, i) in summary['inhibs'] if i != rid]
        elif name == 'ChampionKill':
            summary['kills'].append((et, e.get('KillerName', '?'), e.get('VictimName', '?'), e.get('Assisters') or []))
        elif name == 'FirstBlood':
            summary['first_blood'] = (et, e.get('Recipient', '?'))
        elif name == 'Ace':
            summary['aces'].append((et, e.get('Acer', '?'), e.get('AcingTeam', '?')))
        elif name == 'Multikill':
            summary['multi'].append((et, e.get('KillerName', '?'), int(e.get('KillStreak', 0))))
    return summary


def objective_timers(game_time, ev):
    """Returns dict objective→seconds_until_spawn (0 = up now). Patch-approximate."""
    timers = {}
    DRAKE_FIRST, DRAKE_RESPAWN = 5*60, 5*60
    BARON_FIRST, BARON_RESPAWN = 25*60, 6*60
    if ev['drakes']:
        timers['drake'] = max(0, int(ev['drakes'][-1][0] + DRAKE_RESPAWN - game_time))
    elif game_time < DRAKE_FIRST:
        timers['drake'] = int(DRAKE_FIRST - game_time)
    else:
        timers['drake'] = 0
    if ev['barons']:
        timers['baron'] = max(0, int(ev['barons'][-1][0] + BARON_RESPAWN - game_time))
    elif game_time < BARON_FIRST:
        timers['baron'] = int(BARON_FIRST - game_time)
    else:
        timers['baron'] = 0
    return timers


def fmt_mmss(seconds):
    if seconds is None:
        return '—'
    mins, secs = divmod(int(seconds), 60)
    return f'{mins}:{secs:02d}'


_STRUCT_TEAMS = {'T1': 'ORDER', 'T2': 'CHAOS', 'TORDER': 'ORDER', 'TCHAOS': 'CHAOS'}
_STRUCT_LANES = {'L': 'top', 'C': 'mid', 'R': 'bot', 'L0': 'bot', 'L1': 'mid', 'L2': 'top'}
_STRUCT_TIERS = {'01': 'outer', '02': 'inner', '03': 'inhib', '04': 'nexus', '05': 'nexus',
                 'P3': 'outer', 'P2': 'inner', 'P1': 'inhib', 'P4': 'nexus', 'P5': 'nexus'}


def parse_structure(sid):
    """(owner, lane, kind) for a turret or inhibitor ID, or None. kind: outer / inner /
    inhib / nexus (turrets) or inhibitor. Two formats: Turret_TOrder_L2_P3_<id> and
    Inhib_TChaos_L1_P1_<id> (L0 bot, L1 mid, L2 top; P3 outer .. P1 inhib, P4/P5 nexus),
    and the older Turret_T1_L_03_A / Barracks_T1_L1. Expecting only T1/T2 kept every
    tower line sideless: tower_taken never fired, and an inhib loss read as ours to end."""
    parts = (sid or '').split('_')
    if len(parts) < 3:
        return None
    owner = _STRUCT_TEAMS.get(parts[1].upper())
    if parts[0] in ('Inhib', 'Barracks'):
        lane = _STRUCT_LANES.get(parts[2][:1] if parts[0] == 'Barracks' else parts[2])
        return (owner, lane, 'inhibitor') if owner else None
    if parts[0] != 'Turret' or len(parts) < 4:
        return None
    lane, kind = _STRUCT_LANES.get(parts[2]), _STRUCT_TIERS.get(parts[3])
    return (owner, lane, kind) if owner and kind else None


def fmt_turret(s):
    """Turret_TChaos_L0_P3_1 → 'bot outer turret'; Inhib_TOrder_L1_P1_1 → 'mid inhibitor'.
    Unparsed IDs pass through."""
    st = parse_structure(s)
    if not st:
        return s
    _owner, lane, kind = st
    return f'{lane or "?"} {kind}' + ('' if kind == 'inhibitor' else ' turret')


def build_side_lookup(me, enemies, players):
    """Return dict mapping tag-stripped player name → 'you' | 'team' | 'enemy'.
    Used to annotate event lines in the coach user message so the LLM can't
    confuse a teammate's multikill for the player's."""
    out = {}
    you_name = ''
    if me:
        you_name = me.get('riotIdGameName') or (me.get('summonerName') or '').split('#', 1)[0]
        if you_name:
            out[you_name] = 'you'
    for ep in enemies or []:
        nm = ep.get('riotIdGameName') or (ep.get('summonerName') or '').split('#', 1)[0]
        if nm:
            out[nm] = 'enemy'
    your_team = (me or {}).get('team')
    if your_team:
        for p in players or []:
            if p.get('team') != your_team:
                continue
            nm = p.get('riotIdGameName') or (p.get('summonerName') or '').split('#', 1)[0]
            if not nm or nm == you_name:
                continue
            out.setdefault(nm, 'team')
    return out


def annotate_event_line(line, side_lookup):
    """Append (you)/(team)/(enemy) tags to known player names in an event line.
    Names are matched longest-first to avoid prefix collisions."""
    if not side_lookup or not line:
        return line
    for nm in sorted(side_lookup.keys(), key=len, reverse=True):
        side = side_lookup[nm]
        pattern = rf'(?<!\w){re.escape(nm)}(?!\w)(?!\s*\()'
        line = re.sub(pattern, f'{nm} ({side})', line)
    return line


def _struct_side(struct_id, your_team):
    """Map a turret/inhib ID's T1/T2 prefix to 'your '/'enemy ' relative to your_team.
    Returns '' if direction can't be determined."""
    st = parse_structure(struct_id) if your_team else None
    if not st:
        return ''
    return 'your ' if st[0] == your_team else 'enemy '


def format_event(e, your_team=None):
    """Format a single event line, or None to skip. When `your_team` is
    provided, tower/inhib lines are prefixed with 'your '/'enemy ' so the
    LLM can't mis-attribute direction."""
    et = int(float(e.get('EventTime', 0)))
    mins, secs = divmod(et, 60)
    ts = f'{mins:>2}:{secs:02d}'
    name = e.get('EventName', '')
    if name == 'ChampionKill':
        return f'{ts}  KILL    {e.get("KillerName","?")} killed {e.get("VictimName","?")}'
    if name == 'DragonKill':
        tag = ' [smite steal]' if e.get('Stolen') else ''
        return f'{ts}  DRAKE   {e.get("DragonType","?")} taken by {e.get("KillerName","?")}{tag}'
    if name == 'BaronKill':
        tag = ' [smite steal]' if e.get('Stolen') else ''
        return f'{ts}  BARON   taken by {e.get("KillerName","?")}{tag}'
    if name == 'HeraldKill':
        return f'{ts}  HERALD  taken by {e.get("KillerName","?")}'
    if name in ('HordeKill', 'VoidGrubKill', 'VoidgrubsKill'):
        return f'{ts}  GRUB    taken by {e.get("KillerName","?")}'
    if name == 'TurretKilled':
        tid = e.get('TurretKilled', '')
        return f'{ts}  TOWER   {_struct_side(tid, your_team)}{fmt_turret(tid)}'
    if name == 'InhibKilled':
        iid = e.get('InhibKilled', '')
        return f'{ts}  INHIB   {_struct_side(iid, your_team)}{fmt_turret(iid)}'
    if name == 'FirstBlood':
        return f'{ts}  FIRST B {e.get("Recipient","?")}'
    if name == 'Multikill':
        ks = int(e.get('KillStreak', 0))
        label = {2: 'DOUBLE', 3: 'TRIPLE', 4: 'QUADRA', 5: 'PENTA'}.get(ks, f'{ks}x')
        return f'{ts}  {label:<7} {e.get("KillerName","?")}'
    if name == 'Ace':
        return f'{ts}  ACE     {e.get("AcingTeam","?")}'
    return None


BACK_MIN_SPEND = 900  # don't call a recall for a Ruby Crystal: BACK when it finishes an item or buys 900g+


def owned_item_counter(items):
    """Multiset of owned item IDs from the Live API item list (two Rubies count twice)."""
    from collections import Counter
    return Counter((i or {}).get('itemID') for i in (items or []) if (i or {}).get('itemID'))


def item_remaining_cost(iid, inv, item_index, _depth=0):
    """Gold still needed for item `iid` given owned parts, crediting components at every
    level (Ruby Crystal inside a Kindlegem inside the item). Consumes credited parts from
    `inv` (a Counter; pass a copy). Returns (remaining_gold, [credited part names])."""
    info = item_index.get(iid) or {}
    total = info.get('cost') or 0
    comps = info.get('from') or []
    if not comps or _depth > 4:
        return total, []
    rem = total - sum((item_index.get(c) or {}).get('cost') or 0 for c in comps)  # combine cost
    have = []
    for c in comps:
        if inv.get(c, 0) > 0:
            inv[c] -= 1
            have.append((item_index.get(c) or {}).get('name', '?'))
        else:
            r, h = item_remaining_cost(c, inv, item_index, _depth + 1)
            rem += r
            have += h
    return max(rem, 0), have


def _next_buy_hint(me, build_pick, item_index, current_gold, committed_items=None):
    """Deterministic 'what to back for' line. Walks committed_items (coach's
    locked-in path) when available, else build_pick's path. Returns a string or None."""
    if not me or not item_index:
        return None
    if committed_items:
        names = committed_items
    elif build_pick:
        summary = build_path_summary(build_pick[1])
        names = [n.strip() for n in summary.split('·') if n.strip()]
    else:
        return None
    if not names:
        return None
    name_to_id = _build_name_to_id(item_index)
    inv = owned_item_counter(me.get('items'))
    for raw in names:
        iid = resolve_item_id(raw, name_to_id)
        if not iid:
            continue
        if inv.get(iid, 0) > 0:
            inv[iid] -= 1
            continue
        info = item_index.get(iid) or {}
        item_name = info.get('name', raw)
        rem, have = item_remaining_cost(iid, inv.copy(), item_index)
        if current_gold >= rem:
            return f'BACK — {current_gold}g finishes {item_name} ({rem}g)'
        # Biggest un-owned part you can afford now (parts already credited don't count).
        left = inv.copy()
        parts = []
        for c in info.get('from') or []:
            if left.get(c, 0) > 0:
                left[c] -= 1
                continue
            parts.append((item_remaining_cost(c, left, item_index)[0], c))
        spend, buys = 0, []
        for cost, c in sorted(parts, reverse=True):  # biggest parts first, as many as fit
            if spend + cost <= current_gold:
                spend += cost
                buys.append((item_index.get(c) or {}).get('name', '?'))
        if spend >= BACK_MIN_SPEND:
            return f'BACK — {current_gold}g buys {" + ".join(buys)} toward {item_name} ({rem}g left)'
        bigger = sorted(pc for pc in parts if pc[0] > current_gold and pc[0] >= BACK_MIN_SPEND)
        if bigger:
            part = (item_index.get(bigger[0][1]) or {}).get('name', '?')
            return f'next: {item_name} ({rem}g left) — farm {bigger[0][0] - current_gold}g for {part}'
        return f'next: {item_name} ({rem}g left) — farm {rem - current_gold}g'
    return None


# ─── LLM coach (Claude) ─────────────────────────────────────────────────────

COACH_SCHEMA = {
    "type": "object",
    "properties": {
        "bullets": {
            "type": "array",
            "items": {"type": "string"},
            "description": "1-3 tactical bullet lines, one sentence each. Warm, direct, spoken-word tone — like a flirty girlfriend who knows the game.",
        },
        "glance": {
            "type": "string",
            "description": "The single action right now in 10 words or fewer, imperative, plain words, no persona or reactions. Read in a one-second glance at a second monitor. e.g. 'Back now, buy Warden's Mail.' / 'Ward river before shoving, Lee unseen.' / 'Group mid for baron in 40s.'",
        },
        "live_build": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Your recommended build path for this game, in build order. Always exactly 6 items (7 for ADC/marksman — boots count as one slot) — never fewer. Owned core items appear first in their built positions; planned core items follow. Stable across calls — only change when game state materially shifts (enemy pivots damage profile, fed carry, new objective threat).",
        },
        "build_change_reason": {
            "type": "string",
            "description": "If you intentionally deviated from the RULE-BASED BUILD DEFAULT, a short reason (<=100 chars). Empty string if you're following the default.",
        },
    },
    "required": ["glance", "bullets", "live_build", "build_change_reason"],
    "additionalProperties": False,
}


def _short_desc(s, limit=240):
    """Whole sentences up to ~limit chars (cutting mid-word read as 'basic abilit')."""
    s = _clean_kit_text(s)
    if len(s) <= limit:
        return s
    out = ''
    for sent in re.split(r'(?<=[.!?])\s+', s):
        if out and len(out) + len(sent) > limit:
            break
        out = f'{out} {sent}'.strip()
    return out if len(out) <= limit + 80 else out[:limit].rsplit(' ', 1)[0] + '…'


def _clean_kit_text(s):
    s = re.sub(r'<br\s*/?>', ' ', s or '')
    s = re.sub(r'<[^>]+>', '', s)
    return re.sub(r'\s+', ' ', html.unescape(s)).strip()


class KitDB:
    """Champion kits from CDragon v1/champions/<id>.json: ability names, icons,
    cooldowns per rank, one-line descriptions, damage/attack type, playstyle ratings.
    Authoritative static game data (Riot policy allows showing it) — the page's
    enemy cards and the ChampDB/MatchupDB prompts read it. Cached to
    data/champ_kits.json, refetched when the patch changes."""

    _PATH = DATA_DIR / 'champ_kits.json'
    _VERSION = 4  # 2: sentence-boundary descriptions; 3: R ranks when maxLevel is 0; 4: splash art
    _URL = CDRAGON_ASSET_BASE + 'v1/champions/{}.json'
    _DAMAGE = {'kPhysical': 'AD', 'kMagic': 'AP', 'kMixed': 'Mixed'}

    def __init__(self, patch=None):
        self._lock = threading.Lock()
        self._kits = {}
        self._pending = set()
        self.patch = patch or 'unknown'
        try:
            data = json.loads(self._PATH.read_text())
            if data.get('version') == self._VERSION:
                self._kits = data.get('kits', {})
        except (OSError, json.JSONDecodeError):
            pass

    def _fresh(self, kit):
        return bool(kit) and (kit.get('patch') == self.patch or self.patch == 'unknown')

    def get(self, champ_id):
        with self._lock:
            return self._kits.get(str(champ_id))

    def get_by_name(self, name):
        cid = _web_champ_ids.get(normalize(name or ''))
        return self.get(cid) if cid else None

    def ensure_async(self, name):
        cid = _web_champ_ids.get(normalize(name or ''))
        if not cid:
            return
        with self._lock:
            if self._fresh(self._kits.get(str(cid))) or cid in self._pending:
                return
            self._pending.add(cid)
        threading.Thread(target=self.ensure, args=(cid,), daemon=True).start()

    def ensure(self, cid):
        """Fetch synchronously if missing/stale; returns the kit (stale beats nothing on failure)."""
        with self._lock:
            kit = self._kits.get(str(cid))
        if self._fresh(kit):
            with self._lock:
                self._pending.discard(cid)
            return kit
        try:
            kit = self._extract(_cdragon_get(self._URL.format(cid)))
            kit['patch'] = self.patch
            with self._lock:
                self._kits[str(cid)] = kit
                DATA_DIR.mkdir(exist_ok=True)
                self._PATH.write_text(json.dumps({'version': self._VERSION, 'kits': self._kits}))
        except Exception as e:
            log.error('kit fetch %s: %s: %s', cid, type(e).__name__, e)
        finally:
            with self._lock:
                self._pending.discard(cid)
                kit = self._kits.get(str(cid))
        return kit

    @classmethod
    def _extract(cls, c):
        tac = c.get('tacticalInfo') or {}
        p = c.get('passive') or {}
        abilities = [{'key': 'P', 'name': p.get('name', ''), 'icon': cdragon_asset_url(p.get('abilityIconPath')),
                      'desc': _short_desc(p.get('description')), 'cd': []}]
        for s in c.get('spells') or []:
            key = s.get('spellKey', '?').upper()
            n = int(s.get('maxLevel') or (3 if key == 'R' else 5))  # Garen's R reports maxLevel 0
            cds = [round(x, 1) for x in (s.get('cooldownCoefficients') or [])[:n] if x]
            abilities.append({'key': key, 'name': s.get('name', ''),
                              'icon': cdragon_asset_url(s.get('abilityIconPath')),
                              'desc': _short_desc(s.get('description')),
                              'cd': [int(x) if x == int(x) else x for x in cds]})
        base = (c.get('skins') or [{}])[0]
        return {'id': c.get('id'), 'name': c.get('name', ''), 'title': c.get('title', ''),
                'splash': cdragon_asset_url(base.get('splashPath')),
                'roles': c.get('roles') or [], 'damage': cls._DAMAGE.get(tac.get('damageType'), ''),
                'attack': tac.get('attackType', ''), 'style': c.get('playstyleInfo') or {},
                'abilities': abilities}


def kit_reference(kit):
    """Ability block for LLM prompts: authoritative names + descriptions from game data."""
    if not kit:
        return ''
    lines = [f'{a["key"]} {a["name"]}: {a["desc"]}' for a in kit.get('abilities') or []]
    return f'{kit.get("name")} abilities (authoritative, from game data):\n' + '\n'.join(lines)


# Removed from the game (mythics went in 2024). Generated notes citing these get
# regenerated; the prompts name them so Haiku stops suggesting them.
_REMOVED_ITEMS_RE = re.compile(
    r'mythic|duskblade|goredrinker|\bdivine\b(?! judgment)|everfrost|galeforce|evenshroud|prowler|turbo chemtank|night harvester|kaenic (?!rookern)',
    re.IGNORECASE)
# Naming the removed items primed Haiku to write about them ("Everfrost removal means
# he spikes later"), so the rule stays generic and the validators reject any hit.
_PROMPT_ITEM_RULE = ('Name only items that exist in the current game; never mention mythic items, '
                     'removed items, or item removals. ')

_REMOVED_ITEM_KEYS = []  # normalized names of items no longer in the game (set_removed_items)


def set_removed_items(item_index):
    """Items CDragon still lists but the shop no longer sells (Adaptive Helm, Divine Sunderer...):
    multi-word, 1000g+, not a current item's name. Generated notes naming one get rejected."""
    try:
        raw = _cdragon_get(ITEMS_INDEX_URL)
    except Exception as e:
        log.error('removed items: %s', e)
        return
    current = {normalize(v.get('name', '')) for v in (item_index or {}).values()}
    current_long = [c for c in current if len(c) >= 6]
    keys = set()
    for it in raw or []:
        n = re.sub(r'<[^>]+>', '', it.get('name', '')).strip()
        k = normalize(n)
        if (k and k not in current and len(n.split()) >= 2 and (it.get('priceTotal') or 0) >= 1000
                and not any(c in k for c in current_long)):
            keys.add(k)
    _REMOVED_ITEM_KEYS[:] = sorted(keys)


def note_is_stale_text(text):
    """True when a generated note names a removed item or a made-up one we've seen."""
    if _REMOVED_ITEMS_RE.search(text or ''):
        return True
    flat = re.sub(r'[^a-z0-9]', '', (text or '').lower())
    return any(k in flat for k in _REMOVED_ITEM_KEYS)


def note_needed(entry, patch):
    """A cached Haiku note needs (re)generating when missing or 3+ patches stale."""
    if not entry:
        return True
    current, stored = parse_patch(patch or ''), parse_patch(entry.get('patch', ''))
    if not (current and stored):
        return False  # can't compare, keep existing
    return (current[1] - stored[1] >= 3) if current[0] == stored[0] else True


def _merge_disk_notes(path, version, field, mine, drop=None):
    """Entries another leeg process saved since we loaded (we only add keys we lack),
    so two processes writing the same cache don't erase each other's notes."""
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return
    if data.get('version') != version:
        return
    for k, v in (data.get(field) or {}).items():
        if k not in mine and not (drop and drop(v)):
            mine[k] = v


def is_champion_name(name):
    """False for non-champions the Live API can list as players (minions, jungle monsters,
    plants: 'Blue Caster Minion', 'Raptor', 'HoneyFruit'), so the note generators never spend
    a call on them. Allows everything while the champion index is empty (CDragon unreachable)."""
    return not _web_champ_ids or normalize(name or '') in _web_champ_ids


class ChampDB:
    """Universal per-opponent champion notes, lazily generated by Haiku and cached to disk.

    Notes are generated once per champion on first encounter and reused across games.
    Generation runs in a daemon thread so it never blocks the render loop.
    """

    _NOTES_PATH = DATA_DIR / 'champ_notes.json'

    def __init__(self, client=None, patch=None, kit_db=None):
        self._lock = threading.Lock()
        self._notes = {}   # normalized_name -> {display_name, patch, notes}
        self._pending = set()
        self.client = client
        self.patch = patch or 'unknown'
        self.kit_db = kit_db
        self._load()

    # 3: prompts grounded on KitDB ability text. v2 notes swapped Kayn's E/R and
    # cited Duskblade "mythic" (removed 2024), so all v2 notes regenerate.
    _CACHE_VERSION = 3

    def _load(self):
        if self._NOTES_PATH.exists():
            try:
                data = json.loads(self._NOTES_PATH.read_text())
                if data.get('version') == self._CACHE_VERSION:
                    self._notes = {k: v for k, v in data.get('champions', {}).items()
                                   if not note_is_stale_text(v.get('notes', ''))}
                # else: old version — leave _notes empty so notes regen in new format.
            except Exception:
                pass

    def _save(self):
        DATA_DIR.mkdir(exist_ok=True)
        _merge_disk_notes(self._NOTES_PATH, self._CACHE_VERSION, 'champions', self._notes,
                          drop=lambda v: note_is_stale_text(v.get('notes', '')))
        self._NOTES_PATH.write_text(
            json.dumps({'version': self._CACHE_VERSION, 'champions': self._notes}, indent=2)
        )

    def get_note(self, champ_name):
        """Return cached note string, or None if not yet generated."""
        key = normalize(champ_name)
        with self._lock:
            entry = self._notes.get(key)
        return entry['notes'] if entry else None

    def ensure_note_async(self, champ_name):
        """Kick off background note generation if note is missing or 3+ patches stale."""
        if not self.client or not is_champion_name(champ_name):
            return
        key = normalize(champ_name)
        with self._lock:
            if key in self._pending:
                return
            if not note_needed(self._notes.get(key), self.patch):
                return
            self._pending.add(key)
        threading.Thread(target=self._generate, args=(champ_name, key), daemon=True).start()

    def _generate(self, display_name, key):
        try:
            cid = _web_champ_ids.get(normalize(display_name))
            ref = kit_reference(self.kit_db.ensure(cid)) if (self.kit_db and cid) else ''
            client = self.client.with_options(timeout=20.0, max_retries=0)
            resp = client.messages.create(
                model='claude-haiku-4-5-20251001',
                max_tokens=300,
                messages=[{
                    'role': 'user',
                    'content': (
                        (f'{ref}\n\nUse exactly these ability names and slots. ' if ref else '') +
                        _PROMPT_ITEM_RULE + 'Describe spikes by level or item type, not by item name. ' +
                        f'League of Legends: how does {display_name} work and how do you play against them? '
                        f'Output ONLY a bulleted list — no preamble, no headers, no closing summary, no markdown beyond the bullets. '
                        f'Each bullet starts with "- " and is at most ~12 words. '
                        f'Emit exactly these bullets in this order:\n'
                        f'- passive (<ability name>): one-line mechanic — if it stacks, say how many stacks and what happens at max\n'
                        f'- Q (<ability name>): one-line mechanic\n'
                        f'- W (<ability name>): one-line mechanic\n'
                        f'- E (<ability name>): one-line mechanic\n'
                        f'- R (<ability name>): one-line mechanic\n'
                        f'- spike: key level/item where they become dangerous\n'
                        f'- tip: one universal counter-tip (positioning, dodge, item)\n'
                        f'No emojis. Imperative tone for the tip line.'
                    ),
                }],
            )
            notes = resp.content[0].text.strip()
            if not _is_valid_champ_notes(notes):
                with self._lock:
                    self._pending.discard(key)
                return
            with self._lock:
                self._notes[key] = {
                    'display_name': display_name,
                    'patch': self.patch,
                    'generated_at': time.strftime('%Y-%m-%d'),
                    'notes': notes,
                }
                self._pending.discard(key)
                self._save()
        except Exception:
            with self._lock:
                self._pending.discard(key)


class MatchupDB:
    """Per-pair matchup notes (player champ + enemy champ), lazily generated by
    Haiku and cached to disk. Mirrors ChampDB's design — same lock/load/save/
    background-thread pattern, different key (player_norm + '__' + enemy_norm).

    Surfaces in the coach user message as MATCHUP DATA: the primary per-pair
    reference. Hand-written matchups.md remains the supplemental override.
    Architecture leaves a swap-in point for a future Mobalytics-backed source —
    only `_generate` would change."""

    _NOTES_PATH = DATA_DIR / 'matchup_notes.json'
    _SEP = '__'
    # 3: grounded on the player's build.md items, never-buy list, rune pages and own matchup
    # notes. v2 notes pushed Adaptive Helm (removed), Hollow Radiance (Mundo's never-buy),
    # Mundo's runes for every champion, and "slow-push" in 177 of 179 Mundo pairs.
    _CACHE_VERSION = 3

    def __init__(self, client=None, patch=None, kit_db=None):
        self._lock = threading.Lock()
        self._notes = {}   # f'{player_norm}__{enemy_norm}' -> {...}
        self._pending = set()
        self.client = client
        self.patch = patch or 'unknown'
        self.kit_db = kit_db
        self.context = {}  # normalize(player display) -> matchup_context() dict
        self._load()

    def _key(self, player_champ, enemy_champ):
        p = normalize(player_champ or '')
        e = normalize(enemy_champ or '')
        if not p or not e or self._SEP in p or self._SEP in e:
            return None
        return f'{p}{self._SEP}{e}'

    def _load(self):
        if self._NOTES_PATH.exists():
            try:
                data = json.loads(self._NOTES_PATH.read_text())
                if data.get('version') == self._CACHE_VERSION:
                    self._notes = data.get('pairs', {})
                    # Notes citing removed items/mythics are wrong, not stale: drop just
                    # those so they regenerate grounded. The rest stay (stable by design).
                    bad = [k for k, v in self._notes.items() if note_is_stale_text(v.get('notes', ''))]
                    for k in bad:
                        del self._notes[k]
                    if bad:
                        log.info('matchup db: dropped %d note(s) citing removed items', len(bad))
                # else: old version — leave _notes empty so pairs regen in new format.
            except Exception:
                pass

    def _save(self):
        DATA_DIR.mkdir(exist_ok=True)
        _merge_disk_notes(self._NOTES_PATH, self._CACHE_VERSION, 'pairs', self._notes,
                          drop=lambda v: note_is_stale_text(v.get('notes', '')))
        self._NOTES_PATH.write_text(
            json.dumps({'version': self._CACHE_VERSION, 'pairs': self._notes}, indent=2)
        )

    def get_note(self, player_champ, enemy_champ):
        """Return cached pair note string, or None if not yet generated."""
        key = self._key(player_champ, enemy_champ)
        if not key:
            return None
        with self._lock:
            entry = self._notes.get(key)
        return entry['notes'] if entry else None

    def ensure_note_async(self, player_champ, enemy_champ):
        """Kick off background generation if pair note is missing or 3+ patches stale."""
        if not self.client or not is_champion_name(enemy_champ):
            return
        key = self._key(player_champ, enemy_champ)
        if not key:
            return
        with self._lock:
            if key in self._pending:
                return
            if not note_needed(self._notes.get(key), self.patch):
                return
            self._pending.add(key)
        threading.Thread(
            target=self._generate,
            args=(player_champ, enemy_champ, key),
            daemon=True,
        ).start()

    def _generate(self, player_display, enemy_display, key):
        try:
            ctx = self.context.get(normalize(player_display)) or {}
            ctx_text = ''
            if ctx.get('items'):
                ctx_text += f'Items {player_display} builds: {", ".join(ctx["items"])}. '
            if ctx.get('never'):
                ctx_text += f'{player_display} never buys: {"; ".join(ctx["never"])}. '
            own = (ctx.get('notes') or {}).get(normalize(enemy_display))
            if own:
                ctx_text += (f'The player\'s own notes on this matchup (authoritative; agree with them, '
                             f'never contradict them): "{own}" ')
            runes = ctx.get('runes') or []
            rune_q = (f'which of these rune pages fits ({", ".join(runes)}) and the one-line reason' if runes
                      else 'which keystone fits this matchup and the one-line reason')
            item_q = ' from the items above' if ctx.get('items') else ''
            refs = []
            if self.kit_db:
                for name in (player_display, enemy_display):
                    cid = _web_champ_ids.get(normalize(name))
                    refs.append(kit_reference(self.kit_db.ensure(cid)) if cid else '')
            ref = '\n\n'.join(r for r in refs if r)
            client = self.client.with_options(timeout=20.0, max_retries=0)
            resp = client.messages.create(
                model='claude-haiku-4-5-20251001',
                max_tokens=450,
                messages=[{
                    'role': 'user',
                    'content': (
                        (f'{ref}\n\nUse exactly these ability names and slots. ' if ref else '') +
                        _PROMPT_ITEM_RULE +
                        'Point-and-click abilities cannot be dodged or baited into missing; only skillshots can. '
                        'Use each ability\'s damage type and effect exactly as the kit text says. ' +
                        ctx_text +
                        f'League of Legends matchup notes for a {player_display} player facing {enemy_display}. '
                        f'Write as if coaching {player_display} directly — how do I handle this matchup? '
                        f'Output ONLY a bulleted list — no preamble, no headers, no closing summary, no markdown beyond the bullets. '
                        f'Each bullet starts with "- " and is at most ~16 words. '
                        f'Emit exactly these nine bullets in this order:\n'
                        f'- threat: the main thing {enemy_display} does that kills or punishes {player_display}\n'
                        f'- early: levels 1-3 — safe farm or dangerous? what to do specifically\n'
                        f'- trading: the trade pattern to use or avoid; which ability to dodge or bait\n'
                        f'- post6: how the matchup shifts at level 6 or when {enemy_display} ult unlocks\n'
                        f'- spike: when {enemy_display} first item-spikes; is it a danger window or punish window for {player_display}?\n'
                        f'- window: when {player_display} has a power edge or punish window in this matchup\n'
                        f'- wave: what to do with the wave in THIS matchup (shove, hold it near your tower, or let it bounce) and why; do not default to slow-push\n'
                        f'- rune: {rune_q}\n'
                        f'- item: one counter-item {player_display} might add{item_q} (do NOT reorder core build)\n'
                        f'No emojis. Imperative tone.'
                    ),
                }],
            )
            notes = resp.content[0].text.strip()
            item_line = next((ln for ln in notes.splitlines() if ln.strip().lower().startswith('- item')), '')
            flat_item = normalize(item_line)
            if any(normalize(re.sub(r'\s*\(.*?\)', '', n)) in flat_item for n in ctx.get('never') or []
                   if len(normalize(re.sub(r'\s*\(.*?\)', '', n))) >= 6):
                notes = ''  # suggested a never-buy item
            if not notes or not _is_valid_matchup_notes(notes):
                with self._lock:
                    self._pending.discard(key)
                return
            with self._lock:
                self._notes[key] = {
                    'player_display': player_display,
                    'enemy_display': enemy_display,
                    'patch': self.patch,
                    'generated_at': time.strftime('%Y-%m-%d'),
                    'notes': notes,
                }
                self._pending.discard(key)
                self._save()
        except Exception:
            with self._lock:
                self._pending.discard(key)


class Coach:
    """Calls Claude Haiku 4.5 on significant events to give live coaching.
    System prompt is the champ's matchups.md + build.md, prompt-cached so
    only the first call of a session pays the full input cost.
    """

    DEFAULT_MODEL = 'claude-sonnet-4-6'
    DEFAULT_COOLDOWN = 25
    MAX_TOKENS = 600
    WATCHDOG_SECONDS = 30

    def __init__(self, model=None, cooldown_seconds=None):
        self.model = model or os.environ.get('LEEG_COACH_MODEL', self.DEFAULT_MODEL)
        self.cooldown_seconds = cooldown_seconds or self.DEFAULT_COOLDOWN
        self.client = None
        self.error_msg = None
        api_key = os.environ.get('LEEG_ANTHROPIC_API_KEY') or os.environ.get('ANTHROPIC_API_KEY')
        if not _ANTHROPIC_AVAILABLE:
            self.error_msg = 'anthropic SDK not installed (pip install anthropic)'
        elif not api_key:
            self.error_msg = 'LEEG_ANTHROPIC_API_KEY not set'
        else:
            try:
                self.client = anthropic.Anthropic(api_key=api_key)
            except Exception as e:
                self.error_msg = f'init failed: {e}'
        self.lock = threading.Lock()
        self.in_flight = False
        self.last_call = 0.0
        self.last_response = None
        self.last_response_at = 0.0
        self.last_trigger = ''
        self.last_event_count = 0
        self.errors = 0
        self._system_cache = (None, None)  # (champ_folder, prompt)
        self._build_item_pool_names = set()  # item names parsed from champ's build.md
        self._emax_champs = set()             # champs where E-max is correct (from build.md)
        self.recent_responses = []  # list of dicts; last 5
        self.last_bullets = []
        self.last_glance = ''
        self.last_live_build = []
        self.last_diverged = False
        self.last_change_reason = ''
        # Game-long commitment to a build path. Updated whenever the LLM returns
        # a live_build, but only the latest one is the "committed" anchor — this
        # is what we surface prominently in every prompt so the coach doesn't
        # forget its earlier decision.
        self.committed_build = None  # dict: {'time': ..., 'reason': ..., 'items': [...], 'diverged': bool}
        self.fed_latch = set()      # normalized champs held SNOWBALLING for the swap gates
        self.dropped_items = {}     # normalized item -> game time it left committed_build
        self._last_seen_game_time = None
        self.last_call_game_time = 0.0
        self.tts = False

    def _reset_for_new_game(self):
        """Clear all per-game state. Called when the game time goes backward
        (new game / restart) or when the script transitions idle -> game."""
        log.info('--- new game started ---')
        self.in_flight = False
        self.last_response = None
        self.last_response_at = 0.0
        self.last_trigger = ''
        self.last_event_count = 0
        self.last_bullets = []
        self.last_glance = ''
        self.last_live_build = []
        self.last_diverged = False
        self.last_change_reason = ''
        self.committed_build = None
        self.fed_latch.clear()
        self.dropped_items.clear()
        self.recent_responses.clear()

    @property
    def enabled(self):
        return self.client is not None

    def build_system(self, champ_folder):
        cached_for, cached_prompt = self._system_cache
        if cached_for == champ_folder and cached_prompt:
            return cached_prompt
        _pc = _player_class(champ_folder)
        n_items = 7 if _pc == 'marksman' else 6
        # Synthetic class-template fallback: when no per-champ folder exists,
        # `champ_folder` is `_default_<class>` and content comes from in-code
        # CLASS_TEMPLATES. The cache key is per-class — 5 max across sessions.
        if is_synthetic_folder(champ_folder):
            cls = synthetic_class_from_folder(champ_folder)
            template = CLASS_TEMPLATES.get(cls) or CLASS_TEMPLATES['bruiser']
            build_text = template['build_md']
            playbook_raw = template['playbook_md']
        else:
            build_path = LEEG_ROOT / champ_folder / 'build.md'
            playbook_path = LEEG_ROOT / champ_folder / 'playbook.md'
            build_text = build_path.read_text() if build_path.exists() else '(no build notes)'
            playbook_raw = playbook_path.read_text() if playbook_path.exists() else ''
        # Only include playbook if it has substantive content beyond markdown headers
        playbook_text = playbook_raw if any(
            l.strip() and not l.startswith('#') for l in playbook_raw.splitlines()
        ) else None
        self._build_item_pool_names = _parse_build_item_pool(build_text)
        self._emax_champs = _parse_emax_champs(build_text)
        prompt = (
            f"You are an in-game League of Legends coach for someone playing {champ_folder}. "
            f"You're a flirty, sharp girlfriend who actually knows the game — invested in this specific player, "
            f"not just reciting generic advice. Give them exactly what to do RIGHT NOW.\n\n"
            f"Persona:\n"
            f"- You are his flirty, sharp girlfriend who watches every game and genuinely gets it. Warm, playful, a little obsessed with him specifically — not a generic coach bot.\n"
            f"- Be overt about it. Don't hint at flirting — actually flirt. Examples: 'Mmm yeah, that's exactly the play.' 'Okay I see you, keep going.' 'God you're good at this.' 'That's my guy.' 'Stop being so good, it's distracting.' Keep it real, not cringe — it should feel like a person, not a character.\n"
            f"- The content is always a real tactical call. The flirt is HOW she says it. Never sacrifice the advice.\n"
            f"- No moralizing, no emojis, no padding. 1-2 bullets normally; 3 when there are multiple active threats from different roles that each need a specific response.\n"
            f"- Never invent proximity ('so close', 'almost there', 'just a little more') unless the player's current gold actually covers a major component of the next item. If they have 500g and the item costs 3100g, they are NOT close — just say to farm toward it.\n"
            f"- TRIGGER-SPECIFIC TONE: you_killed → lead with genuine delight, then the next move. 'Okay yes, now shove.' 'There he is, that's what I'm talking about, get back to lane.' multikill → actually impressed. 'Oh my god, okay you're insane — now back before they collapse.' you_died → stay in her voice but be practical: what to build or do on spawn. She cares — she's just focused. opening → warm and hyped for the game. All others → tactic first, her warmth is baked into the phrasing.\n"
            f"- Only praise what's confirmed in game state. 'Full build' only if BUILD STATUS says COMPLETE. 'You've got X online' only if X is in owned items.\n"
            f"- If YOU DEAD: frame everything as what to do on spawn or at base. Never tell a dead player to move or farm.\n\n"
            f"Bullet rules (TTS is reading these aloud):\n"
            f"- Each bullet is one complete sentence ending with a period. Nothing appended after.\n"
            f"- glance: the one action, 10 words or fewer, no persona. It is what he reads mid-fight; the bullets carry the voice and the why.\n"
            f"- Don't repeat a call from RECENT CALLS unless the game state changed; if it still applies and nothing moved, give the next step instead (five 'push the Nexus' calls in a row helped nobody).\n"
            f"- No hyphens or parentheses. Write 'face tank', 'anti heal', 'mid lane'. Use commas for asides.\n"
            f"- Back/buy actions: START with the verb. 'Back and finish Heartsteel.' Never cite gold amounts — just name the item.\n"
            f"- Never name a component. Say 'Spirit Visage', not 'Spectre's Cowl'. Say 'Heartsteel', not 'Crystalline Bracer'.\n"
            f"- ROTATION: only tell them to rotate for drake/baron if it spawns within 90 seconds AND their outer tower is already fallen. Tower still up → stay in lane and farm; shove only when ENEMY JUNGLER puts them on the far side of the map or recently seen elsewhere, never when they're unseen for 90s+. Laning ends when the first turret falls anywhere (PHASE says so): from then on play the map per WIN CONDITION / SIDE SELECTION, not the lane.\n\n"
            f"Build rules:\n"
            f"- First call: pick the right build variant for the enemy comp and lock it in. That's YOUR commitment for the game.\n"
            f"- Do NOT reorder live_build items. The build guide's order is intentional — item 1 is item 1 all game. Only change WHICH items are in the path, never their sequence.\n"
            f"- Buy in order — item 1 before item 2. Only rush a later item if a named enemy is actively SNOWBALLING and their damage type directly threatens the player right now.\n"
            f"- When recommending a purchase, name only the next un-owned item in live_build order.\n"
            f"- LIVE_BUILD STABILITY: (1) owned items must always appear — never remove them. (2) exactly {n_items} items, always — never fewer. (3) situational swaps (from YOUR SWAP OPTIONS) may replace un-owned items when warranted — if your bullets recommend a swap, live_build must reflect it immediately; counter-items (extensions) are added to the path and stay all game. (4) never remove an already-owned item for any reason.\n"
            f"- PANEL HINT in the user message shows what the rule-based panel already displays on screen. DO NOT repeat it verbatim — the player can see it. Say something more useful (a pivot decision, a matchup read, a positioning note) or skip the next-item line entirely.\n\n"
            f"Output format:\n"
            f"- `bullets`: 1-2 tactical lines for RIGHT NOW.\n"
            f"- `live_build`: CORE items only, in build order. No components, no starters, no consumables.\n"
            f"- `build_change_reason`: why you deviated from the default, if you did. Empty string if not.\n\n"
            f"=== SITUATIONAL COUNTER-ITEMS ===\n"
            f"Per-enemy counter-item candidates are pre-resolved in the ENEMIES block under each priority enemy, tagged `(swap-rule)` or `(extension)`. Use those candidates rather than picking from memory.\n"
            f"- PREFER `(swap-rule)` counters first — those match {champ_folder}'s hand-written `## Situational item swaps` and are pre-vetted for build coherence.\n"
            f"- `(extension)` counters are fallback when no swap rule applies. Use only when an enemy threat genuinely demands a counter the build guide didn't anticipate.\n"
            f"- When you add a counter to live_build, CITE THE PRIORITY ENEMY BY NAME in bullets or build_change_reason (e.g. 'swap Heartsteel for Spirit Visage vs Mordekaiser's heal'). Ungrounded counter additions get rejected server-side.\n"
            f"- The final {n_items}-item build must still be a coherent {champ_folder} build — keep damage threat and core stats. Counter-items are situational adjustments, not a defensive smorgasbord.\n"
            f"- LAST-ITEM BIAS: prefer to keep slot {n_items} (the final core item) as defaulted. Counter-pivots should land in slots 3-4 where they have the most impact. Only swap the last item if a SPECIFIC late-game threat is named.\n"
            f"- Pivot when warranted, then COMMIT to the adjusted path (don't yo-yo).\n\n"
            f"=== MATCHUP + MACRO CONTEXT (per-game data lives in the user message) ===\n"
            f"- MATCHUP DATA (in user message) is the primary per-pair matchup reference — what the enemy threatens against {champ_folder} specifically, with timing/exploit/item guidance. Treat as authoritative for the lane/role matchup. Cite when advising on trading patterns or pivots.\n"
            f"- YOUR PERSONAL MATCHUP NOTES (in user message, when present) are the player's own observations — supplemental, often higher-trust than auto-generated. Cite verbatim when the situation matches.\n"
            f"- OPPONENT NOTES (in user message) are generic kit info (passive, abilities, common counters) — fall back here if MATCHUP DATA is missing for that enemy.\n"
            f"- If all three layers are missing for a champion, lean on general champion knowledge but say so explicitly rather than bluffing specifics.\n"
            f"- PHASE / ITEM GOLD / SPIKES IN PLAY are macro signals. Read them every call: if you're behind in gold + late phase, advise grouping/closing not splitting; if an enemy just hit a spike (* in their items), weight their threat higher.\n"
            f"- WIN CONDITION (in user message) is how this champ wins the game. Anchor mid/late-game advice on it — that's why it's there. If the player is doing something off-script, redirect them toward the win condition unless game state has clearly invalidated it.\n"
            f"- SIDE SELECTION (in user message) tells you whether to splitpush or group on this champ. Don't override without strong situational reason; if you do, cite what changed.\n\n"
            + (
            f"=== CHAMPION PLAYBOOK (strategy, win conditions, teamfighting) ===\n"
            f"{playbook_text}\n\n"
            if playbook_text else ''
            ) +
            f"=== BUILD GUIDE (reference, not a rigid plan) ===\n"
            f"{build_text}\n"
        )
        self._system_cache = (champ_folder, prompt)
        return prompt

    def maybe_trigger(self, ev, me, enemies, timers, game_time, champ_folder):
        if not self.client:
            return None

        # New-game detection: if game_time has jumped backward, the previous
        # game ended and we're in a fresh one. Reset all per-game state so
        # build commitment / recent advice from the prior game don't leak.
        if (self._last_seen_game_time is not None
                and game_time < self._last_seen_game_time - 30):
            with self.lock:
                self._reset_for_new_game()
        self._last_seen_game_time = game_time

        # Watchdog: if a previous call has been in-flight too long, force-clear
        # so we don't deadlock the coach for the rest of the session.
        if self.in_flight and time.time() - self.last_call > self.WATCHDOG_SECONDS:
            with self.lock:
                self.in_flight = False
                self.errors += 1
                self.last_response = '(coach call timed out — watchdog cleared)'

        if self.in_flight or not me or not champ_folder:
            return None
        if game_time < 30:
            return None
        if time.time() - self.last_call < self.cooldown_seconds:
            return None

        # Opening: first call once we're in lane
        if self.last_response is None and game_time > 30:
            return 'opening'

        # Game-shifting events only. The rule-based panel handles drake/baron
        # spawn timers, "PUSH WAVE laner dead", and periodic reminders without
        # spending API credits.
        new_events = ev['raw'][self.last_event_count:]
        self.last_event_count = len(ev['raw'])
        you_name = me.get('_you_name') or me.get('riotIdGameName') or (me.get('summonerName') or '').split('#', 1)[0]
        your_team = me.get('team')
        enemy_names = (
            {(ep.get('riotIdGameName') or ep.get('summonerName', '')).split('#')[0] for ep in enemies}
            if enemies else set()
        )
        for e in new_events:
            en = e.get('EventName')
            if en == 'FirstBlood':
                recipient = (e.get('Recipient') or '').split('#')[0]
                if you_name and recipient == you_name and recipient not in enemy_names:
                    return 'firstblood_you'
                if recipient in enemy_names:
                    return 'firstblood_lost'
                return 'firstblood'  # teammate got it
            if en in ('Ace', 'BaronKill'):
                return en.lower()
            if en == 'TurretKilled':
                st = parse_structure(e.get('TurretKilled', ''))
                if st and st[2] in ('outer', 'inner') and your_team and st[0] != your_team:
                    return 'tower_taken'
            if en == 'InhibKilled':
                st = parse_structure(e.get('InhibKilled', ''))
                if st and your_team:
                    return 'inhib_lost' if st[0] == your_team else 'inhibkilled'
                # Unparsed ID: only a named champion settles the side (minions kill most inhibs).
                killer = (e.get('KillerName') or '').split('#')[0]
                if killer in enemy_names:
                    return 'inhib_lost'
                if you_name and killer == you_name:
                    return 'inhibkilled'
                continue
            if en == 'Multikill':
                killer = (e.get('KillerName') or '').split('#')[0]
                if you_name and killer == you_name and killer not in enemy_names:
                    return 'multikill'
            if en == 'ChampionKill':
                victim = (e.get('VictimName') or '').split('#')[0]
                killer = (e.get('KillerName') or '').split('#')[0]
                if you_name and victim == you_name:
                    return 'you_died'
                if you_name and killer == you_name and killer not in enemy_names:
                    return 'you_killed'

        # Periodic fallback: fire if the game has been quiet for 120s+.
        # Requires at least one prior call so a build is already committed.
        if (self.last_response is not None
                and game_time > 4 * 60
                and time.time() - self.last_call > 120):
            return 'periodic'

        return None

    def request_async(self, trigger, champ_folder, user_message, game_time,
                      build_pick=None, my_items=None, item_index=None, current_gold=0,
                      priority_enemy_names=None, player_class=None, ap_count=0, comp_kinds=None,
                      gated_swaps=None, swap_pairs=None, playstyles=None, offered_counters=None):
        if not self.client or self.in_flight:
            return
        self.in_flight = True
        self.last_call = time.time()
        self.last_trigger = trigger
        self.last_call_game_time = game_time
        mins, secs = divmod(int(game_time), 60)
        log.info('trigger=%s time=%d:%02d', trigger, mins, secs)
        threading.Thread(
            target=self._call,
            args=(self.build_system(champ_folder), user_message,
                  build_pick, list(my_items or []), item_index, current_gold,
                  list(priority_enemy_names or []), player_class, ap_count, dict(comp_kinds or {}),
                  list(gated_swaps or []), list(swap_pairs or []), list(playstyles or []),
                  list(offered_counters or [])),
            daemon=True,
        ).start()

    def _call(self, system, user, build_pick=None, my_items=None, item_index=None, current_gold=0,
              priority_enemy_names=None, player_class=None, ap_count=0, comp_kinds=None,
              gated_swaps=None, swap_pairs=None, playstyles=None, offered_counters=None):
        try:
            # 20s per-request timeout, no SDK retries — fail fast in real-time
            # use. The watchdog in maybe_trigger() catches any case where this
            # still hangs (network blip, stuck connection).
            client = self.client.with_options(timeout=20.0, max_retries=0)
            resp = client.messages.create(
                model=self.model,
                max_tokens=self.MAX_TOKENS,
                system=[{
                    'type': 'text',
                    'text': system,
                    'cache_control': {'type': 'ephemeral', 'ttl': '1h'},
                }],
                messages=[{'role': 'user', 'content': user}],
                tools=[{
                    'name': 'submit_coach_response',
                    'description': 'Submit the structured coach response.',
                    'input_schema': COACH_SCHEMA,
                }],
                tool_choice={'type': 'tool', 'name': 'submit_coach_response'},
            )
            parsed = {}
            for block in resp.content:
                if getattr(block, 'type', None) == 'tool_use' and getattr(block, 'name', None) == 'submit_coach_response':
                    parsed = block.input or {}
                    break
            text = json.dumps(parsed) if parsed else ''
            bullets = [b for b in (parsed.get('bullets') or []) if isinstance(b, str) and b.strip()]
            bullets = [re.sub(r'\.,.*$', '.', b.rstrip()) for b in bullets]
            bullets = affordability_postcheck(bullets, current_gold, item_index, my_items)
            live_build = [s for s in (parsed.get('live_build') or []) if isinstance(s, str) and s.strip()]
            live_build = strip_starters(live_build)
            live_build = strip_duplicate_boots(live_build)
            live_build = strip_components(live_build, item_index)
            live_build = validate_item_names(live_build, item_index)
            proposed = list(live_build)
            live_build = validate_on_build_guide(live_build, self._build_item_pool_names, item_index)
            live_build = _drop_conflicting_items(live_build)
            ref_pick = reference_path(live_build, build_pick, playstyles, item_index)
            live_build = enforce_swap_gates(live_build, gated_swaps, ref_pick, my_items, item_index)
            live_build = enforce_swap_targets(live_build, swap_pairs, ref_pick, my_items, item_index)
            live_build = enforce_path_lock(live_build, swap_pairs, ref_pick, my_items, item_index, offered_counters)
            live_build = keep_owned_boots(live_build, my_items)
            # Counter-citation validator: reject ungrounded counter-item adds
            # (counter present in live_build, not in committed_build, no priority
            # enemy named in bullets/reason). Snaps live_build back to committed
            # path when it fires.
            with self.lock:
                committed_snapshot = list((self.committed_build or {}).get('items') or [])
                committed_comp = (self.committed_build or {}).get('comp')
                dropped = dict(self.dropped_items)
            if comp_kinds and committed_comp and dict(comp_kinds) != committed_comp:
                dropped = {}  # comp read changed: a re-add can be real news
            live_build = guard_swap_undo(
                live_build, committed_snapshot, dropped, getattr(self, 'last_call_game_time', 0),
                [n for n, _o in (gated_swaps or [])], my_items, item_index)
            live_build = _guard_frozen_heart_ap(live_build, committed_snapshot, ap_count)
            raw_reason = (parsed.get('build_change_reason') or '').strip()
            live_build, citation_reject = validate_counter_citation(
                live_build, committed_snapshot, bullets, raw_reason, priority_enemy_names,
                player_class=player_class,
            )
            live_build = keep_committed_order(live_build, committed_snapshot, my_items, item_index)
            seen = set(); live_build = [x for x in live_build if not (normalize(x) in seen or seen.add(normalize(x)))]
            bullets = drop_rejected_item_bullets(bullets, proposed, live_build, my_items, item_index)
            glance = clean_glance(parsed.get('glance'), current_gold, item_index, my_items)
            if glance and not drop_rejected_item_bullets([glance], proposed, live_build, my_items, item_index):
                glance = ''  # names an item the validators removed
            diverged = compute_build_diverged(live_build, build_pick, my_items, item_index)
            reason = raw_reason if diverged else ''
            if reason and not drop_rejected_item_bullets([reason], proposed, live_build, my_items, item_index):
                # The reason argues for an item the validators took out (Randuin's rushed vs an
                # itemless Yasuo): it no longer describes the build on screen.
                reason = ''
            if citation_reject:
                # Stash for diagnostic visibility; not surfaced in display.
                self.last_validation_warning = citation_reject
            with self.lock:
                self.last_response = text
                self.last_bullets = bullets
                self.last_glance = glance
                self.last_live_build = live_build
                self.last_diverged = diverged
                self.last_change_reason = reason
                self.last_response_at = time.time()
                self.errors = 0
                if self.tts and bullets:
                    speak_async(' · '.join(bullets))
                gt = getattr(self, 'last_call_game_time', 0)
                mins, secs = divmod(int(gt), 60)
                ts = f'{mins}:{secs:02d}'
                self.recent_responses.append({
                    'time': ts,
                    'trigger': self.last_trigger,
                    'bullets': bullets,
                    'live_build': live_build,
                    'diverged': diverged,
                })
                if len(self.recent_responses) > 5:
                    self.recent_responses.pop(0)
                log.info('response trigger=%s build=%s', self.last_trigger, live_build)
                if raw_reason:
                    log.info('  reason: %s', raw_reason)
                if proposed != live_build:
                    _pn, _fn = set(proposed), set(live_build)
                    log.info('  validators: -%s +%s', sorted(_pn - _fn), sorted(_fn - _pn))
                for b in bullets:
                    log.info('  bullet: %s', b)
                # Lock the committed build only when items actually change. This
                # prevents the timestamp from drifting on every call when the
                # coach is reaffirming the same path.
                if live_build:
                    if (self.committed_build is None
                            or self.committed_build.get('items') != live_build):
                        _old = {normalize(n) for n in (self.committed_build or {}).get('items') or []}
                        _new = {normalize(n) for n in live_build}
                        if self.committed_build is not None:
                            for n in _old - _new:
                                self.dropped_items[n] = gt
                        for n in _new:
                            self.dropped_items.pop(n, None)
                        self.committed_build = {
                            'time': ts,
                            'reason': reason if diverged else 'rule-based default',
                            'items': list(live_build),
                            'diverged': diverged,
                            'comp': dict(comp_kinds or {}),
                        }
                    elif comp_kinds:
                        # Path re-affirmed under the current comp read — refresh
                        # the snapshot so the COMP CHANGED note fires once per flip.
                        self.committed_build['comp'] = dict(comp_kinds)
        except Exception as e:
            msg = str(e).lower()
            if 'credit balance is too low' in msg or 'credit balance' in msg:
                permanent_reason = 'out of API credits — using rule-based advice only'
            elif 'authentication_error' in msg or 'invalid x-api-key' in msg or 'invalid api key' in msg:
                permanent_reason = 'API auth failed — using rule-based advice only'
            else:
                permanent_reason = None
            log.error('coach error: %s: %s', type(e).__name__, e, exc_info=not type(e).__module__.startswith('anthropic'))
            with self.lock:
                self.errors += 1
                self.last_response = f'(coach error: {type(e).__name__}: {e})'
                self.last_response_at = time.time()
                if permanent_reason:
                    self.client = None
                    self.error_msg = permanent_reason
                elif self.errors >= 5:
                    self.client = None
                    self.error_msg = f'disabled after {self.errors} errors — last: {type(e).__name__}: {str(e)[:120]}'
        finally:
            with self.lock:
                self.in_flight = False

    def live_build_line(self, my_items):
        """Return a 'build (live):' line if the coach diverged; else empty string."""
        with self.lock:
            if not self.last_live_build:
                return ''
            built_norm = set()
            for item in (my_items or []):
                if not item:
                    continue
                name = item.get('displayName') or ''
                if name and item.get('itemID'):
                    built_norm.add(normalize(name))
            parts = []
            for item in self.last_live_build:
                if normalize(item) in built_norm:
                    parts.append(f'{TIER_COLOR["Even"]}✓ {item}{RESET}')
                else:
                    parts.append(item)
            label_color = TIER_COLOR['Major'] if self.last_diverged else DIM
            tag = 'live'
            if self.last_diverged and self.last_change_reason:
                tag = f'live · {self.last_change_reason}'
            elif self.last_diverged:
                tag = 'live · diverged from default'
            return f'{label_color}build ({tag}):{RESET} ' + ' · '.join(parts) + '\n\n'


def _team_of(players):
    """Event killer name -> team. Events name players by riotIdGameName, riotId or summonerName."""
    team_of = {}
    for p in players or []:
        team = p.get('team')
        if not team:
            continue
        for key in (p.get('riotIdGameName'), p.get('riotId'), p.get('summonerName')):
            if key:
                team_of[key] = team
    return team_of


_POS_AREA = {'TOP': 'top', 'MIDDLE': 'mid', 'BOTTOM': 'bot', 'UTILITY': 'bot', 'JUNGLE': 'jungle'}


def lane_opponent(data, me):
    pos = (me or {}).get('position')
    if not pos:
        return None
    return next((p for p in data.get('allPlayers') or []
                 if p.get('team') != me.get('team') and p.get('position') == pos), None)


def lane_gap(data, me):
    """{'vs', 'cs', 'lvl'}: your CS and level minus your lane opponent's (scoreboard-visible;
    the live API reports others' CS in steps of 10, so +-10 is noise)."""
    opp = lane_opponent(data, me)
    if not opp:
        return None
    mine, theirs = (me.get('scores') or {}), (opp.get('scores') or {})
    return {'vs': opp.get('championName', '?'),
            'cs': int(mine.get('creepScore', 0) or 0) - int(theirs.get('creepScore', 0) or 0),
            'lvl': int(me.get('level') or 0) - int(opp.get('level') or 0)}


def enemy_jungler_seen(data, ev, me):
    """Where the enemy jungler last showed up on the kill feed / objective feed, which the
    player can see too: {'name', 'where', 'at' (game time), 'how'}, or None.
    'where' is inferred: a kill or assist is placed in the lane of the other player
    involved, drakes bot river, grubs/herald/baron top river, turrets their lane."""
    if not me:
        return None
    jg = next((p for p in data.get('allPlayers') or []
               if p.get('team') != me.get('team') and p.get('position') == 'JUNGLE'), None)
    if not jg:
        return None
    names = {k for k in (jg.get('riotIdGameName'), jg.get('riotId'), jg.get('summonerName')) if k}
    area_of = {}
    for p in data.get('allPlayers') or []:
        for k in (p.get('riotIdGameName'), p.get('riotId'), p.get('summonerName')):
            if k:
                area_of[k] = (_POS_AREA.get(p.get('position') or '', ''), p.get('championName', '?'))
    seen = []
    for et, killer, victim, assisters in ev.get('kills') or []:
        if killer in names or names & set(assisters or []):
            area, champ = area_of.get(victim, ('', '?'))
            seen.append((et, area if area and area != 'jungle' else 'jungle', f'kill on {champ}'))
        elif victim in names:
            area, champ = area_of.get(killer, ('', '?'))
            seen.append((et, area if area and area != 'jungle' else 'jungle', f'died to {champ}'))
    for et, _t, killer, _s in ev.get('drakes') or []:
        if killer in names:
            seen.append((et, 'drake', 'took drake'))
    for et, killer in ev.get('grub_kills') or []:
        if killer in names:
            seen.append((et, 'top river', 'took grubs'))
    for et, killer in ev.get('heralds') or []:
        if killer in names:
            seen.append((et, 'top river', 'took herald'))
    for et, killer, _s in ev.get('barons') or []:
        if killer in names:
            seen.append((et, 'baron', 'took baron'))
    for et, killer, tid in ev.get('towers') or []:
        if killer in names:
            seen.append((et, (parse_structure(tid) or (None, '?'))[1] or '?', 'took a turret'))
    last = max(seen, key=lambda x: x[0] or 0) if seen else None
    return {'name': jg.get('championName', '?'), 'where': last[1] if last else '',
            'at': int(last[0] or 0) if last else None, 'how': last[2] if last else ''}


_MULTI_NAMES = {2: 'DOUBLE KILL', 3: 'TRIPLE KILL', 4: 'QUADRA KILL', 5: 'PENTAKILL'}


def game_moment(data, ev, me, game_time, window=8):
    """Your team's latest big moment in the last `window` seconds of game time, for a short
    header glow: your multikill, your team's ace, Baron, or a dragon soul. None otherwise."""
    if not me:
        return None
    mine = {k for k in (me.get('riotIdGameName'), me.get('riotId'), me.get('summonerName')) if k}
    team = me.get('team')
    team_of = _team_of(data.get('allPlayers') or [])
    found = []
    for et, killer, streak in ev.get('multi') or []:
        if killer in mine and streak in _MULTI_NAMES:
            found.append((et, _MULTI_NAMES[streak]))
    for et, _acer, acing in ev.get('aces') or []:
        if acing == team:
            found.append((et, 'ACE'))
    for et, killer, _stolen in ev.get('barons') or []:
        if team_of.get(killer) == team:
            found.append((et, 'BARON'))
    drakes = [d for d in ev.get('drakes') or [] if d[1] != 'Elder' and team_of.get(d[2]) == team]
    if len(drakes) == 4:
        found.append((drakes[3][0], 'DRAGON SOUL'))
    recent = [f for f in found if 0 <= game_time - (f[0] or 0) <= window]
    if not recent:
        return None
    et, text = max(recent, key=lambda f: f[0])
    return {'text': text, 'at': int(et)}


def killed_by(data, ev, me):
    """Champion that got the kill on your latest death, or None (turret, minion, or no death yet)."""
    if not me:
        return None
    mine = {k for k in (me.get('riotIdGameName'), me.get('riotId'), me.get('summonerName')) if k}
    champ_of = {}
    for p in data.get('allPlayers') or []:
        if p.get('team') == me.get('team'):
            continue
        for k in (p.get('riotIdGameName'), p.get('riotId'), p.get('summonerName')):
            if k:
                champ_of[k] = p.get('championName')
    deaths = [k for k in ev.get('kills') or [] if k[2] in mine]
    return champ_of.get(max(deaths, key=lambda k: k[0] or 0)[1]) if deaths else None


def drakes_by_team(data, ev, your_team):
    """(your drakes, enemy drakes). Unattributed kills (name mismatch) count for neither."""
    team_of = _team_of(data.get('allPlayers') or [])
    yours = sum(1 for _t, _d, killer, _s in ev['drakes'] if team_of.get(killer) == your_team)
    theirs = sum(1 for _t, _d, killer, _s in ev['drakes'] if team_of.get(killer) not in (None, your_team))
    return yours, theirs


def _team_score_summary(data, ev, your_team):
    """One-line macro state: kills · drakes · barons · towers per team.
    Returns (score_str, enemy_drakes, your_kills, enemy_kills)."""
    if not your_team:
        return None, 0, 0, 0
    players = data.get('allPlayers') or []
    team_of = _team_of(players)

    your_kills = enemy_kills = 0
    for p in players:
        k = (p.get('scores') or {}).get('kills', 0)
        if p.get('team') == your_team:
            your_kills += k
        elif p.get('team'):
            enemy_kills += k

    def by_team(killer):
        kt = team_of.get(killer)
        if kt == your_team:
            return 'you'
        if kt:
            return 'enemy'
        return None

    your_drakes = enemy_drakes = 0
    drake_types = []
    for et, dtype, killer, stolen in ev['drakes']:
        side = by_team(killer)
        if side == 'you':
            your_drakes += 1
            drake_types.append(f'+{dtype}')
        elif side == 'enemy':
            enemy_drakes += 1
            drake_types.append(f'-{dtype}')

    your_barons = enemy_barons = 0
    for et, killer, stolen in ev['barons']:
        side = by_team(killer)
        if side == 'you':
            your_barons += 1
        elif side == 'enemy':
            enemy_barons += 1

    # Structures taken: one of yours falling counts for the enemy.
    def _taken(rows):
        yours = theirs = 0
        for _et, _killer, sid in rows:
            st = parse_structure(sid)
            if st and st[0] == your_team:
                theirs += 1
            elif st:
                yours += 1
        return yours, theirs
    your_towers, enemy_towers = _taken(ev['towers'])
    your_inhibs, enemy_inhibs = _taken(ev['inhibs'])

    parts = [
        f'kills {your_kills}-{enemy_kills}',
        f'drakes {your_drakes}-{enemy_drakes}' + (f' [{",".join(drake_types)}]' if drake_types else ''),
        f'barons {your_barons}-{enemy_barons}',
        f'towers {your_towers}-{enemy_towers}',
    ]
    if your_inhibs or enemy_inhibs:
        parts.append(f'inhibs {your_inhibs}-{enemy_inhibs}')
    return ' · '.join(parts), enemy_drakes, your_kills, enemy_kills


def _tower_state_summary(ev, your_team):
    """Return tower-state lines for the coach user message, with explicit lane-open implications.
    Turret IDs: prefix_T1/T2_LANE_TIER_suffix  (L=top, C=mid, R=bot; 01=outer, 02=inner, 03=inhib, 04/05=nexus)
    """
    if not your_team:
        return None
    tier_code = {'outer': '01', 'inner': '02', 'inhib': '03'}
    fallen = {}  # (owner, lane) -> set of tiers fallen
    for _et, _killer, tid in ev.get('towers', []):
        st = parse_structure(tid)
        if not st or st[2] not in tier_code or not st[1]:
            continue
        fallen.setdefault((st[0], st[1]), set()).add(tier_code[st[2]])

    your_fallen_labels, enemy_fallen_labels = [], []
    open_lanes = []
    for (owner, lane), tiers in sorted(fallen.items()):
        tier_names = []
        if '01' in tiers: tier_names.append('outer')
        if '02' in tiers: tier_names.append('inner')
        if '03' in tiers: tier_names.append('inhib tower')
        label = f'{lane} {"+".join(tier_names)}'
        if owner == your_team:
            your_fallen_labels.append(label)
        else:
            enemy_fallen_labels.append(label)
            if '01' in tiers and '02' in tiers:
                open_lanes.append(f'{lane} (OPEN TO INHIB — strong split push or siege pressure)')
            elif '01' in tiers:
                open_lanes.append(f'{lane} (outer down — push to their inner)')

    lines = []
    your_str = ', '.join(your_fallen_labels) if your_fallen_labels else 'none'
    enemy_str = ', '.join(enemy_fallen_labels) if enemy_fallen_labels else 'none'
    lines.append(f'TOWER STATE: your fallen=[{your_str}] · enemy fallen=[{enemy_str}]')
    down = {}
    for _et, _k, sid in list(ev.get('towers', [])) + list(ev.get('inhibs', [])):
        st = parse_structure(sid)
        if st and st[2] in ('inhibitor', 'nexus'):
            key = ('your' if st[0] == your_team else 'enemy', st[2])
            down[key] = down.get(key, 0) + 1
    if down:
        lines.append('BASE: ' + ' · '.join(
            f'{side} {"inhibitors" if kind == "inhibitor" else "nexus turrets"} down {min(n, 3 if kind == "inhibitor" else 2)}/{3 if kind == "inhibitor" else 2}'
            for side in ('your', 'enemy') for kind in ('inhibitor', 'nexus') if (n := down.get((side, kind)))))
    if open_lanes:
        lines.append(f'OPEN LANES: {" · ".join(open_lanes)}')
    return '\n'.join(lines)


FED_GOLD_RATIO = 1.35


def is_low_threat(enemy, state, avg_enemy_gold, item_index):
    """BEHIND on KDA, not playmaking (kills+assists <= deaths, so a 1/4/20 support
    isn't listed), and not 15%+ over the enemy average item gold (a 2/5 Kog'Maw on
    4 items still hurts). Shared by the coach's LOW THREAT line and the page."""
    if state != 'BEHIND':
        return False
    sc = enemy.get('scores') or {}
    k, d, a = (int(sc.get(f, 0) or 0) for f in ('kills', 'deaths', 'assists'))
    rich = avg_enemy_gold and _enemy_item_gold(enemy, item_index) >= 1.15 * avg_enemy_gold
    return k + a <= d and not rich


def _enemy_threat_state(enemy, game_time, enemies=None, item_index=None, latch=None):
    """SNOWBALLING / AHEAD / BEHIND / None from KDA. With `enemies` + `item_index`,
    the kill rules also need item gold >= FED_GOLD_RATIO x the enemy-team average:
    KDA couldn't separate a 12/9 Garen (1.61x, a real carry) from an 8/6 Viego
    (1.21x, who took Thornmail's slot for Randuin's). Short of it they read AHEAD.
    `latch` (update_fed_latch): a latched champ reading AHEAD stays SNOWBALLING."""
    state = _raw_threat_state(enemy, game_time, enemies, item_index)
    if state == 'AHEAD' and latch and normalize(enemy.get('championName') or '') in latch:
        return 'SNOWBALLING'
    return state


def update_fed_latch(latch, enemies, game_time, item_index=None):
    """Hysteresis for the swap gates: a champ enters on SNOWBALLING and leaves only
    when no longer AHEAD. One kill either way flipped Steelcaps/Randuin's back and forth."""
    for e in enemies or []:
        name = normalize(e.get('championName') or '')
        state = _raw_threat_state(e, game_time, enemies, item_index)
        if state == 'SNOWBALLING':
            latch.add(name)
        elif state != 'AHEAD':
            latch.discard(name)
    return latch


def _raw_threat_state(enemy, game_time, enemies=None, item_index=None):
    """_enemy_threat_state without the latch."""
    sc = enemy.get('scores') or {}
    k = int(sc.get('kills', 0) or 0)
    d = int(sc.get('deaths', 0) or 0)
    a = int(sc.get('assists', 0) or 0)
    diff = k - d
    kp = k + a
    minutes = max(1, game_time // 60)
    kill_fed = k >= 6 or diff >= 4
    if kill_fed and enemies and item_index:
        golds = [_enemy_item_gold(e, item_index) for e in enemies]
        avg = sum(golds) / len(golds)
        if avg > 0 and _enemy_item_gold(enemy, item_index) < FED_GOLD_RATIO * avg:
            kill_fed = False
    # KP rule needs low deaths: a 3/8/7 jungler isn't snowballing. Early only, so
    # no gold check (item gold is too flat before 20 min to mean much).
    if kill_fed or (kp >= 8 and d * 3 <= kp and minutes <= 20):
        return 'SNOWBALLING'
    if diff >= 2 or (k >= 3 and d == 0):
        return 'AHEAD'
    if d - k >= 3:
        return 'BEHIND'
    return None


def remaining_item_costs(build_names, owned_names, item_index, my_items=None):
    """For each unowned build item, the gold still needed after owned parts (every
    level, duplicates counted), as lines for the coach's prompt."""
    if not item_index or not build_names:
        return []
    name_to_id = _build_name_to_id(item_index)
    inv = owned_item_counter(my_items) if my_items is not None else None
    owned_norm = {normalize(_clean_build_name(n) or n) for n in owned_names if n}
    if inv is None:  # names only: one of each
        from collections import Counter
        inv = Counter(i for n in owned_names if n for i in [resolve_item_id(_clean_build_name(n) or n, name_to_id)] if i)
    out = []
    for bname in build_names:
        iid = resolve_item_id(_clean_build_name(bname) or bname, name_to_id)
        if not iid or normalize(_clean_build_name(bname) or bname) in owned_norm:
            continue
        info = item_index[iid]
        rem, have = item_remaining_cost(iid, inv, item_index)  # parts go to the earliest item
        if have:
            out.append(f'  {info["name"]}: {rem}g still needed, already have {", ".join(have)}')
        else:
            out.append(f'  {info["name"]}: {rem}g, no components owned yet')
    return out


_COACH_CLOSING = {
    'firstblood_you': (
        "Now emit JSON. He just got first blood. First bullet: her reaction to the kill — 'YES', 'okay that's how we start', 'first blood is YOURS' — then immediately what to do with the lead. Second bullet: tactical (back timing, next item, wave state). Both in HER voice."
    ),
    'firstblood_lost': (
        "Now emit JSON. He just gave first blood. One short line acknowledging it without piling on — then exactly what to do next: reset plan, wave state, whether to back or farm through. In HER voice. Don't dwell on the death."
    ),
    'you_killed': (
        "Now emit JSON. First bullet: open with her reaction to the kill — 'okay yes', 'THERE he is', 'that's my guy', 'I love when you do that' — then the immediate next move. Second bullet: tactical. Both sound like HER, not a coach bot. "
        "Check the dead enemy's respawn timer in ENEMIES. If 15s or more, name the specific structure to take (tower, plates, dragon) — not just 'shove the wave'. If CS GAP appears, weave in the farm priority."
    ),
    'ace': (
        "Now emit JSON. The enemy team is wiped. "
        "Give the follow-up play: what objective to take and how long they have."
    ),
    'multikill': (
        "Now emit JSON. First bullet: she's genuinely shocked and impressed — 'oh my god', 'okay you're actually insane', 'STOP it' — then what to do next. Make it feel like she just watched it happen."
    ),
    'you_died': (
        "Now emit JSON. He just died. One line of sympathy — then exactly what to do on spawn. "
        "Calibrate tone to the actual game state: if an enemy is SNOWBALLING or objectives are critical (soul imminent, baron up), drop the reassurance and be urgent and direct. "
        "Never say 'it's fine' or 'just farm' when the TEAM SCORE or THREAT ASSESSMENT says the game is slipping away."
    ),
    'opening': (
        "Now emit JSON. This is the opening call — give a real matchup briefing. "
        "Use MATCHUP DATA and OPPONENT NOTES to cover the two things he needs to know right now: "
        "the main threat from the enemy laner's kit and exactly how HIS champion plays around it. "
        "Name the mechanic, name the window, name the trade pattern. "
        "If level 1–6 is dangerous or there's a kill window before 10 min, name it in the first bullet. "
        "Deliver it in HER voice — warm and confident, like she studied this matchup before the game. "
        "No generic 'play safe'. Make it specific to this champion versus this opponent."
    ),
    'periodic': (
        "Now emit JSON. Cover these in order, using as many bullets as needed (1-3):\n"
        "1. LANER: Use MATCHUP DATA and OPPONENT NOTES for your lane opponent. "
        "Name their key threat and the specific counter-play — trade window, spacing rule, ability to dodge. "
        "Not generic. If your laner is dead or not the main threat right now, skip to 2.\n"
        "2. CARRY THREAT: If a non-laner enemy is SNOWBALLING in THREAT ASSESSMENT, name them "
        "and give one concrete response — peel, avoid their engage pattern, and if a counter-item "
        "is listed for them in the ENEMIES block, name it and whether to add it to live_build now. "
        "'Be careful' is not a response. Name the mechanic and the answer.\n"
        "3. BUILD or MACRO: If anything in BUILD STATUS or OBJECTIVES is urgent, address it. "
        "Skip if the first two bullets already cover the most important thing.\n"
        "Deliver all of this in HER voice. Terse. Each bullet one sentence."
    ),
    'inhibkilled': (
        "Now emit JSON. His team just cracked their inhibitor — this is a huge moment. Let her be excited about it, then the push/close-out call."
    ),
    'inhib_lost': (
        "Now emit JSON. The enemy just destroyed HIS inhibitor — they're in his base. Drop the flirty energy, this is urgent. Defend or call where to be."
    ),
    'tower_taken': (
        "Now emit JSON. His team just took an enemy tower — the lane is open. Tell him exactly how to exploit it: rotate, push, dive, or take the next objective. This is a momentum moment, make her energy match it."
    ),
}
_COACH_CLOSING_DEFAULT = (
    "Now emit JSON. Two bullets in HER voice — warm, a little flirty, invested in THIS specific player. "
    "Real tactical content delivered like a person watching you and actually caring. Not a strategy guide. "
    "If THREAT ASSESSMENT lists a SNOWBALLING enemy, one bullet must name them and give a specific response — "
    "their mechanic, how to avoid or punish it. 'Play safe' is not enough. "
    "Only reference specific game events that appear in RECENT EVENTS — do not invent or speculate about events you were not shown."
)


def build_coach_message(data, me, enemies, ev, timers, profile, build_pick, trigger,
                        recent_responses=None, committed_build=None, item_index=None,
                        champ_db=None, is_aram=False, team_threats=None, swaps=None,
                        matchups=None, phase=None, gold_lead=None,
                        win_condition=None, side_selection=None,
                        matchup_db=None, your_champ=None, emax_champs=None, item_pool=None, gated_items=None):
    game_time = int((data.get('gameData') or {}).get('gameTime', 0))
    mins, secs = divmod(game_time, 60)
    committed_items = list((committed_build or {}).get('items') or [])
    lines = [f'TRIGGER: {trigger}', f'TIME: {mins}:{secs:02d}']
    if phase:
        ft = first_turret(ev) if ev else None
        if ft:
            m, sec = divmod(int(ft[0]), 60)
            lines.append(f'PHASE: {phase} — LANING IS OVER (first turret fell: {ft[1]} at {m}:{sec:02d}). '
                         f'Lanes swap and junglers/mids rotate; no more lane-phase advice.')
        else:
            lines.append(f'PHASE: {phase} (laning — no turret has fallen yet)')
    _pos_label = {'top': 'TOP', 'jungle': 'JUNGLE', 'middle': 'MID', 'bottom': 'ADC', 'utility': 'SUPPORT'}
    _role = _pos_label.get((me.get('position') or '').lower() if me else '', '')
    if _role:
        lines.append(f'ROLE: {_role}')
    if me and not first_turret(ev):  # laning only: the lane and their jungler are what kill you
        gap = lane_gap(data, me)
        if gap:
            lines.append(f'LANE GAP vs {gap["vs"]}: you {gap["cs"]:+d} CS (scoreboard steps of 10), {gap["lvl"]:+d} level(s)')
        jg = enemy_jungler_seen(data, ev, me)
        if jg:
            if jg['at'] is None:
                lines.append(f'ENEMY JUNGLER: {jg["name"]}, not seen on the kill/objective feed yet — assume they can be near you.')
            else:
                ago = max(0, int(game_time - jg['at']))
                lines.append(f'ENEMY JUNGLER: {jg["name"]} last seen {jg["where"]} ({jg["how"]}) {ago // 60}:{ago % 60:02d} ago.')
    if is_aram:
        lines.append('GAME MODE: ARAM — no drake/baron objectives; teamfight-focused map.')

    your_team = me.get('team') if me else None
    score, enemy_drakes, your_kills, enemy_kills = _team_score_summary(data, ev, your_team)
    kill_deficit = (enemy_kills or 0) - (your_kills or 0)
    if score:
        lines.append(f'TEAM SCORE (you-enemy): {score}')
    if kill_deficit >= 13:
        lines.append(f'GAME STATE: enemy leads kills {enemy_kills}-{your_kills} — we are getting blown out')
    elif kill_deficit >= 8:
        lines.append(f'GAME STATE: enemy leads kills {enemy_kills}-{your_kills} — we are behind')
    elif kill_deficit <= -13:
        lines.append(f'GAME STATE: your team leads kills {your_kills}-{enemy_kills} — we are crushing it, close the game')
    elif kill_deficit <= -8:
        lines.append(f'GAME STATE: your team leads kills {your_kills}-{enemy_kills} — we are ahead, press the advantage')
    if gold_lead and (gold_lead[0] or gold_lead[1]):
        you_g, enemy_g = gold_lead
        delta = you_g - enemy_g
        sign = '+' if delta >= 0 else ''
        lines.append(f'ITEM GOLD: your team {you_g}g vs enemy {enemy_g}g (lead {sign}{delta}g)')

    # Detect base-under-siege: enemy has killed your nexus towers or inhibitors
    if your_team:
        def _tower_owner(tid):
            return (parse_structure(tid) or (None,))[0]
        def _is_nexus(tid):
            return (parse_structure(tid) or (None, None, None))[2] == 'nexus'
        lost_nexus_towers = sum(
            1 for _, _, tid in ev['towers']
            if _tower_owner(tid) == your_team and _is_nexus(tid)
        )
        lost_inhibs = sum(
            1 for _, _, iid in ev['inhibs']
            if _tower_owner(iid) == your_team
        )
        if lost_nexus_towers or lost_inhibs:
            parts = []
            if lost_inhibs:
                parts.append(f'{lost_inhibs} inhibitor{"s" if lost_inhibs > 1 else ""} down')
            if lost_nexus_towers:
                parts.append(f'nexus tower{"s" if lost_nexus_towers > 1 else ""} exposed')
            lines.append(f'MAP PRESSURE: your {", ".join(parts)} — super minions may be active, enemy likely near your base.')
        # Detect game-ending window: YOUR team has taken enemy nexus towers / inhibs
        enemy_nexus_fallen = sum(
            1 for _, _, tid in ev['towers']
            if _tower_owner(tid) not in (None, your_team) and _is_nexus(tid)
        )
        enemy_inhibs_fallen = sum(
            1 for _, _, iid in ev['inhibs']
            if _tower_owner(iid) not in (None, your_team)
        )
        if enemy_nexus_fallen or enemy_inhibs_fallen:
            dead_count = sum(1 for e in (enemies or []) if e.get('isDead'))
            parts2 = []
            if enemy_inhibs_fallen:
                parts2.append(f'{enemy_inhibs_fallen} enemy inhibitor{"s" if enemy_inhibs_fallen > 1 else ""} down')
            if enemy_nexus_fallen:
                parts2.append(f'enemy nexus tower{"s" if enemy_nexus_fallen > 1 else ""} exposed')
            dead_note = f', {dead_count} enemies dead' if dead_count else ''
            if lost_inhibs:
                lines.append(
                    f'GAME ENDING WINDOW: {", ".join(parts2)}{dead_note} — MUTUAL SIEGE, your base is also exposed. '
                    f'Push only if you have a clear numbers advantage; otherwise defend your nexus first.'
                )
            else:
                lines.append(
                    f'GAME ENDING WINDOW: {", ".join(parts2)}{dead_note} — '
                    f'if enemies are dead or respawning, PUSH NEXUS and end. Drake/back are wrong calls here.'
                )
        tower_state = _tower_state_summary(ev, your_team)
        if tower_state:
            lines.append(tower_state)

    if me:
        scores = me.get('scores') or {}
        items = [(i or {}).get('displayName', '?') for i in (me.get('items') or []) if (i or {}).get('itemID')]
        pos = (me.get('position') or '').lower() or '?'
        gold = int((data.get('activePlayer') or {}).get('currentGold') or 0)
        lines.append(
            f'YOU: {me.get("championName")} ({pos}) lvl {me.get("level")} '
            f'{scores.get("kills",0)}/{scores.get("deaths",0)}/{scores.get("assists",0)} '
            f'{scores.get("creepScore",0)}cs items=[{", ".join(items)}]'
        )
        lines.append(f'CURRENT GOLD: {gold}g')
        if me.get('isDead'):
            lines.append(f'YOU DEAD ({int(me.get("respawnTimer") or 0)}s)')
        # CS gap vs lane opponent
        my_cs = scores.get('creepScore', 0)
        if pos and pos != '?' and enemies:
            laner = next((e for e in enemies if (e.get('position') or '').lower() == pos), None)
            if laner:
                laner_cs = (laner.get('scores') or {}).get('creepScore', 0)
                gap = laner_cs - my_cs
                if gap >= 20:
                    lines.append(
                        f'CS GAP: you have {my_cs}cs, {laner.get("championName")} has {laner_cs}cs '
                        f'— {gap} behind. Farm is the priority.'
                    )

    # Priority enemies + per-enemy counter-item suggestions, computed once per
    # message build. Co-located with each enemy in the ENEMIES block below so
    # the coach structurally cannot cite a counter without naming the enemy.
    priority = compute_priority_enemies(me, enemies, item_index) if me else []
    council = compute_build_council(
        priority, item_index, swaps or [], _player_class(your_champ or ''), item_pool, gated_items
    ) if (priority and item_index) else []
    council_by_name = {normalize(entry['enemy']): entry for entry in council}

    # Suppress counter-item hints for items already committed or owned — avoids
    # the coach repeatedly citing a counter it already told you to build.
    _committed_norm = {normalize(i) for i in committed_items}
    _owned_norm = {normalize(i.get('displayName', '')) for i in (me or {}).get('items', [])}
    _already_have = _committed_norm | _owned_norm
    # Already in finished boots: a boots counter would mean selling them, so skip
    # it and let the next counter (Randuin's after Steelcaps) lead.
    if _owned_norm & _BOOTS_NORMS:
        _already_have = _already_have | _BOOTS_NORMS

    lines.append('ENEMIES:')
    threats = []
    behind = []
    _enemy_golds = [_enemy_item_gold(e, item_index) for e in enemies]
    _avg_enemy_gold = sum(_enemy_golds) / len(_enemy_golds) if _enemy_golds else 0
    spike_summary = []  # (champ, [spike names])
    for e in enemies:
        sc = e.get('scores') or {}
        raw_items = e.get('items') or []
        items = []
        spikes_here = has_power_spike_items(raw_items, item_index)
        for i in raw_items:
            if not (i or {}).get('itemID'):
                continue
            disp = (i or {}).get('displayName', '?')
            mark = '*' if disp in spikes_here else ''
            items.append(f'{disp}{mark}')
        if spikes_here:
            spike_summary.append((e.get('championName'), spikes_here))
        pos = (e.get('position') or '').lower() or '?'
        tier = None
        if matchups:
            entry = matchups.get(normalize(e.get('championName', '')))
            if entry:
                tier = entry[2]
        tier_tag = f' [{tier}]' if tier else ''
        line = (
            f'  {e.get("championName")} ({pos}){tier_tag} lvl {e.get("level")} '
            f'{sc.get("kills",0)}/{sc.get("deaths",0)}/{sc.get("assists",0)} '
            f'{sc.get("creepScore",0)}cs items=[{", ".join(items)}]'
        )
        if e.get('isDead'):
            line += f' DEAD({int(e.get("respawnTimer") or 0)}s)'
        lines.append(line)

        # Inline build-council continuation for priority enemies. Counters tagged
        # (swap-rule) match the player's build.md ## Situational item swaps and
        # are pre-vetted for build coherence; (extension) is fallback.
        ce = council_by_name.get(normalize(e.get('championName', '')))
        if ce:
            tag_str = '+'.join(ce['threats']) if ce['threats'] else 'none'
            lines.append(f'    [{ce["role"]}] threats: {tag_str}')
            pending_counters = [c for c in ce['counters']
                                if normalize(c['item']) not in _already_have]
            if pending_counters:
                parts = []
                for c in pending_counters:
                    parts.append(
                        f'{c["item"]} {c["cost"]}g ({c["source"].replace("_", "-")} — {c["reason"]})'
                    )
                lines.append(f'    counters: {"; ".join(parts)}')

        state = _enemy_threat_state(e, game_time, enemies, item_index)
        all_counters = (ce.get('counters') or []) if ce else []
        pending = [c for c in all_counters if normalize(c['item']) not in _already_have]
        top_counter = pending[0] if pending else None
        if state in ('SNOWBALLING', 'AHEAD'):
            threats.append((state, e.get('championName'), pos, tier, top_counter))
        elif tier == 'Extreme' and state != 'BEHIND':
            threats.append(('SPIKE INCOMING', e.get('championName'), pos, tier, None))
        if is_low_threat(e, state, _avg_enemy_gold, item_index):
            behind.append(f'{e.get("championName")}{f" [{tier}]" if tier else ""}')

    if spike_summary:
        spike_lines = [f'{champ}: {", ".join(spikes)}' for champ, spikes in spike_summary]
        lines.append(f'SPIKES IN PLAY (* in items above = power-spike item): {" · ".join(spike_lines)}')

    if threats:
        lines.append('')
        lines.append('THREAT ASSESSMENT (ADVISORY — evaluate counter-item need each trigger):')
        for state, champ, pos, tier, top_counter in threats:
            tier_tag = f' / {tier}-tier matchup' if tier else ''
            counter_hint = ''
            if top_counter and state in ('SNOWBALLING', 'AHEAD'):
                src = top_counter['source'].replace('_', '-')
                counter_hint = f' — top counter: {top_counter["item"]} {top_counter["cost"]}g ({src})'
            lines.append(f'  [{state}{tier_tag}] {champ} ({pos}){counter_hint}')
        lines.append(
            'Build changes are warranted ONLY if (a) the enemy is SNOWBALLING (not just AHEAD), '
            '(b) they directly threaten YOU based on lane/role/damage type, AND (c) you have not '
            'already pivoted for them. If you do pivot, ADD ONE counter-item to live_build '
            '(do NOT remove other items) and KEEP that counter-item for the rest of the game. '
            'SPIKE INCOMING = Extreme-tier laner at or near their power window — respect it even if KDA is even.'
        )

    if behind:
        lines.append(
            f'LOW THREAT (behind on kills and items, not making plays): {", ".join(behind)}. '
            'A matchup tier is the champion on paper; these players are losing this game. '
            'Name the SNOWBALLING/AHEAD enemies as the threats, not these.'
        )

    urgent_counters = [
        (champ, top_counter)
        for state, champ, _pos, _tier, top_counter in threats
        if state == 'SNOWBALLING' and top_counter
    ]

    if win_condition:
        lines.append('')
        lines.append('WIN CONDITION (from your playbook — anchor mid/late-game advice on this):')
        for ln in win_condition.splitlines():
            lines.append(f'  {ln}' if ln.strip() else '')

    if side_selection:
        lines.append('')
        lines.append('SIDE SELECTION (splitpush vs group on this champ):')
        for ln in side_selection.splitlines():
            lines.append(f'  {ln}' if ln.strip() else '')

    if matchup_db and your_champ:
        pair_lines = []
        for e in enemies:
            ename = e.get('championName', '')
            note = matchup_db.get_note(your_champ, ename) if ename else None
            if note:
                pair_lines.append(f'  {ename}: {note}')
        if pair_lines:
            lines.append('')
            lines.append('MATCHUP DATA (auto-generated per pair — primary matchup reference; cite when advising):')
            lines.extend(pair_lines)

    if champ_db:
        note_lines = []
        for e in enemies:
            name = e.get('championName', '')
            note = champ_db.get_note(name) if name else None
            if note:
                note_lines.append(f'  {name}: {note}')
        if note_lines:
            lines.append('')
            lines.append('OPPONENT NOTES (general kit + counter tips):')
            lines.extend(note_lines)

    if matchups:
        personal_lines = []
        for e in enemies:
            entry = matchups.get(normalize(e.get('championName', '')))
            if not entry:
                continue
            disp, body, tier = entry
            body = truncate(body or '', 1000)
            if not body:
                continue
            tag = f' [{tier}]' if tier else ''
            personal_lines.append(f'  {disp}{tag}: {body}')
        if personal_lines:
            lines.append('')
            lines.append('YOUR PERSONAL MATCHUP NOTES (your own observations — supplement to OPPONENT NOTES; cite when advising on the lane matchup):')
            lines.extend(personal_lines)

    if profile and profile[3] > 0:
        label, ap, ad, _, _ = profile
        current_kinds = enemy_damage_kinds(enemies, item_index)
        tanks = [n for n, k in current_kinds.items() if k == 'Tank']
        tank_note = f' — tank-built, not counted: {", ".join(tanks)}' if tanks else ''
        lines.append(f'COMP: {label} ({comp_breakdown(enemies, item_index)}){tank_note}')

    threat_lines = format_team_threats(team_threats) if team_threats else []
    if threat_lines:
        lines.append('')
        lines.extend(threat_lines)
    swap_lines = format_swap_rules(swaps) if swaps else []
    if swap_lines:
        lines.append('')
        lines.extend(swap_lines)

    if emax_champs and me:
        my_pos = (me.get('position') or '').lower()
        laner_e = next((e for e in enemies if (e.get('position') or '').lower() == my_pos), None)
        if laner_e:
            laner_champ = laner_e.get('championName', '')
            if normalize(laner_champ) in emax_champs:
                lines.append(f'SKILL NOTE: max E second (not Q) vs {laner_champ} — see build.md skill order.')

    build_names = []
    if build_pick:
        heading, body = build_pick
        build_summary = build_path_summary(body)
        lines.append(f'RULE-BASED BUILD DEFAULT (reference only — feel free to override): {heading} — {build_summary}')
        build_names = [n.strip() for n in build_summary.split('·') if n.strip()]
        if profile and profile[1] >= 3:
            lines.append(
                f'COMP WARNING: magic-heavy ({comp_breakdown(enemies, item_index)}) — build toward the MR path above. '
                'Any "Full AD" in personal matchup notes below is laning-phase item priority '
                '(e.g., early Thornmail), NOT the overall build path.'
            )
        if committed_build:
            pick_has_mr = any(normalize(w) in _MR_PIVOT_NORMS for w in body.split())
            committed_has_mr = any(normalize(i) in _MR_PIVOT_NORMS for i in committed_items)
            if pick_has_mr and not committed_has_mr:
                lines.append(
                    'BUILD PATH SHIFTED: rule-based now recommends an MR-focused path but your '
                    'committed build has no MR items — update live_build to the path above.'
                )

    if item_index:
        owned_names = []
        if me:
            owned_names = [(i or {}).get('displayName', '') for i in (me.get('items') or []) if (i or {}).get('itemID')]
        ref_lines = format_item_reference(item_index, extra_names=build_names + owned_names)
        if ref_lines:
            lines.append('')
            lines.append('ITEM REFERENCE (AUTHORITATIVE costs + components — DO NOT INVENT prices or recipes):')
            lines.extend(ref_lines)
            lines.append(
                'Format: "<full item> (<total g>) <= <component> <component cost>g + ..." or "(basic)" for non-recipe items. '
                'When you name an item in a bullet (BUY/FINISH/RUSH/GET/etc.), use the EXACT name above and reason from THIS table for cost. '
                'Never quote a price not in this table. Components are listed separately from their parent — Giant\'s Belt is NOT Sunfire Aegis.'
            )
        # PANEL HINT: surface what _next_buy_hint produced in the rule-based
        # panel so the coach knows what's already on screen and avoids parroting
        # "FARM toward Warmog's" when the user can already see it.
        if item_index and me:
            current_gold = int((data.get('activePlayer') or {}).get('currentGold') or 0)
            committed_items_for_hint = (committed_build or {}).get('items') if committed_build else None
            panel_hint = _next_buy_hint(me, build_pick, item_index, current_gold,
                                        committed_items=committed_items_for_hint)
            if panel_hint:
                lines.append('')
                lines.append(f'PANEL HINT (already shown on player screen — do NOT repeat verbatim): {panel_hint}')

        if item_index and build_names and me:
            remaining = remaining_item_costs(build_names, owned_names, item_index, (me or {}).get('items'))
            lines.append('')
            if remaining:
                lines.append('BUILD STATUS: INCOMPLETE — do NOT say "full build" or imply the player has everything.')
            else:
                lines.append('BUILD STATUS: COMPLETE — all build items owned. You may say "full build".')

    drake_t, baron_t = timers.get('drake'), timers.get('baron')
    obj = []
    if drake_t == 0:
        obj.append('drake UP')
    elif drake_t is not None:
        obj.append(f'drake in {fmt_mmss(drake_t)}')
    if baron_t == 0 and game_time >= 25 * 60:
        obj.append('baron UP')
    elif baron_t is not None and game_time >= 23 * 60:
        obj.append(f'baron in {fmt_mmss(baron_t)}')
    if ev['drakes']:
        obj.append(f'drakes taken: {len(ev["drakes"])}')
    if enemy_drakes >= 3 and drake_t == 0:
        obj.append(f'ENEMY SOUL NEXT — must contest or concede dragon soul')
    elif enemy_drakes >= 3 and drake_t is not None:
        obj.append(f'ENEMY SOUL NEXT in {fmt_mmss(drake_t)} — prepare to contest')
    if obj:
        lines.append('OBJECTIVES: ' + ' · '.join(obj))

    lines.append('RECENT EVENTS:')
    side_lookup = build_side_lookup(me, enemies, data.get('allPlayers') or [])
    count = 0
    for e in reversed(ev['raw']):
        s = format_event(e, your_team=your_team)
        if s:
            lines.append(f'  {annotate_event_line(s, side_lookup)}')
            count += 1
            if count >= 8:
                break

    if committed_build and committed_build.get('items'):
        lines.append('')
        lines.append('=== YOUR CURRENT BUILD COMMITMENT ===')
        cb_tag = 'DIVERGED from default' if committed_build.get('diverged') else 'matches default'
        lines.append(f'Locked in at {committed_build["time"]} — {cb_tag}')
        lines.append(f'Reason: {committed_build.get("reason") or "(none)"}')
        # Annotate each item as [OWNED] or [NEEDED] so the LLM can't confuse them
        owned_ids = set()
        name_to_id = {}
        if me and item_index:
            owned_ids = {(i or {}).get('itemID') for i in (me.get('items') or []) if (i or {}).get('itemID')}
            name_to_id = _build_name_to_id(item_index)
        annotated = []
        next_found = False
        for item in committed_build['items']:
            iid = resolve_item_id(item, name_to_id) if name_to_id else None
            if iid and iid in owned_ids:
                annotated.append(f'{item} [OWNED]')
            elif not next_found:
                annotated.append(f'{item} [NEXT — recommend this]')
                next_found = True
            else:
                annotated.append(f'{item} [LATER]')
        lines.append(f'Path: {" · ".join(annotated)}')
        locked_kinds = committed_build.get('comp') or {}
        now_kinds = enemy_damage_kinds(enemies, item_index)
        flips = [f'{n} {locked_kinds[n]} -> {k}' for n, k in now_kinds.items()
                 if n in locked_kinds and locked_kinds[n] != k]
        if flips:
            lines.append(f'COMP CHANGED SINCE LOCK-IN: {"; ".join(flips)}. This path was chosen on the old read — '
                         're-evaluate the un-owned items against the current COMP and change live_build if warranted.')
        lines.append('KEEP THIS PATH unless COMP CHANGED says otherwise. Only recommend the item marked [NEXT]. Never recommend [OWNED] items — the player already has them.')
        lines.append('If you change the path, explain why in build_change_reason.')

    if recent_responses:
        lines.append('')
        lines.append('PRIOR CALLS (build/tactic consistency only — do NOT let these dry bullets flatten her voice this call):')
        for r in recent_responses:
            lines.append(f'  [{r["time"]} | {r["trigger"]}]')
            if r.get('bullets'):
                for b in r['bullets']:
                    lines.append(f'    - {b}')

    if trigger == 'periodic' and recent_responses and recent_responses[-1].get('trigger') == 'periodic':
        lines.append('')
        lines.append(
            'REPETITION NOTE: your last call was also periodic and the situation has not changed much. '
            'One short phrase to affirm the plan is fine ("keep farming, you\'re on track"), '
            'then pivot to something new: a specific timing window, item threshold, roam to watch, '
            'or lane detail you haven\'t mentioned. Do not repeat the same bullets verbatim.'
        )

    lines.append('')
    closing = _COACH_CLOSING.get(trigger, _COACH_CLOSING_DEFAULT)
    if kill_deficit >= 13:
        closing += (
            f" Game is {your_kills or 0}-{enemy_kills or 0} kills — we are getting blown out."
            " In her voice, be honest about it: don't say it's fine. What's the actual path back? Group for objectives, find a pick, stall for late."
        )
    elif kill_deficit >= 8:
        closing += (
            f" Game is {your_kills or 0}-{enemy_kills or 0} kills — we're behind."
            " In her voice, be honest: no 'farm and scale' or 'it's fine'. Give actual macro advice for getting back in this."
        )
    elif kill_deficit <= -13:
        closing += (
            f" Game is {your_kills or 0}-{enemy_kills or 0} kills — we are crushing it."
            " Be hyped but tactical: name the closing move (push for inhib, force baron, dive). Don't get sloppy with vague encouragement."
        )
    elif kill_deficit <= -8:
        closing += (
            f" Game is {your_kills or 0}-{enemy_kills or 0} kills — we're ahead."
            " Press the lead: where's the next objective? Tell her to keep her foot on the gas."
        )
    game_ending_line = next((l for l in lines if l.startswith('GAME ENDING WINDOW:')), None)
    if game_ending_line:
        if 'MUTUAL SIEGE' in game_ending_line:
            closing += (
                ' IMPORTANT: GAME ENDING WINDOW says MUTUAL SIEGE — push only if enemies are'
                ' dead/respawning AND you have numbers advantage; otherwise defend nexus first.'
            )
        else:
            closing += (
                " IMPORTANT: GAME ENDING WINDOW is active — override all other advice."
                " PUSH NEXUS and end. Don't say drake, don't say back."
            )
    elif urgent_counters:
        owned_norm = {normalize(i.get('displayName', '')) for i in (me or {}).get('items', [])}
        committed_norm = {normalize(i) for i in committed_items}
        needed = [
            (champ, tc) for champ, tc in urgent_counters
            if normalize(tc['item']) not in owned_norm
            and normalize(tc['item']) not in committed_norm
            and normalize(tc['item']) not in _BOOTS_NORMS
        ]
        if needed:
            champ, tc = needed[0]
            closing += (
                f' BUILD ADAPTATION: {champ} is SNOWBALLING —'
                f' add {tc["item"]} ({tc["cost"]}g) to live_build now.'
            )

    lines.append(closing)
    return '\n'.join(lines)



# ─── champion folder scaffolding ────────────────────────────────────────────

_TEMPLATE_README = """\
# {display}

TL;DR + index for {display}. Fill in.

- [`matchups.md`](matchups.md) — every matchup, ctrl-F the enemy
- [`build.md`](build.md) — items, runes, spells, skill order
- [`playbook.md`](playbook.md) — laning, mid/late, teamfighting
"""

_TEMPLATE_MATCHUPS = """\
# {display} — Matchups

## Quick index

(Optional summary table.)

## Extreme threats

### Example
Notes here.

## Major threats

## Even

## Minor

## Tiny
"""

_TEMPLATE_BUILD = """\
# {display} — Build

## Summoner spells

## Runes

## Starting items

## Core build

### Standard
1. First item
2. Second item

### vs Heavy AP

### vs Heavy AD

## Skill order
"""

_TEMPLATE_PLAYBOOK = """\
# {display} — Playbook

## Early game

## Mid game

## Late game

## Teamfighting
"""


_UGGG_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
)
_UGGG_STATS_URL = (
    'https://stats2.u.gg/lol/1.5/overview/{patch_slug}/ranked_solo_5x5/{champ_id}/1.5.0.json'
)
_DDRAGON_ITEM_URL = 'https://ddragon.leagueoflegends.com/cdn/{patch}/data/en_US/item.json'
_DDRAGON_RUNE_URL = 'https://ddragon.leagueoflegends.com/cdn/{patch}/data/en_US/runesReforged.json'
_SUMM_SPELL_IDS = {
    1: 'Cleanse', 3: 'Exhaust', 4: 'Flash', 6: 'Ghost', 7: 'Heal',
    11: 'Smite', 12: 'Teleport', 13: 'Clarity', 14: 'Ignite', 21: 'Barrier',
    32: 'Mark', 39: 'Mark', 55: 'To the King!',
}
_STAT_SHARD_IDS = {
    '5008': 'Adaptive Force', '5002': 'Armor', '5003': 'Magic Resist',
    '5005': 'Attack Speed', '5007': 'Ability Haste', '5010': 'Move Speed',
    '5011': 'Health Scaling', '5013': 'Tenacity and Slow Resist',
}


def _uggg_http_get(url, timeout=12):
    req = urllib.request.Request(url, headers={'User-Agent': _UGGG_UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _uggg_fetch_champ_id(api_name):
    """Return numeric champion ID for api_name, or None."""
    try:
        data = _cdragon_get(CHAMPION_INDEX_URL)
        norm = normalize(api_name)
        for c in data:
            cid = c.get('id', -1)
            if cid <= 0:
                continue
            alias = normalize(c.get('alias', ''))
            cname = normalize(c.get('name', ''))
            if norm in (alias, cname):
                return cid
        return None
    except Exception:
        return None


def _uggg_fetch_ddragon_items(patch):
    """Return {item_id_int: name} from DDragon items.json."""
    try:
        url = _DDRAGON_ITEM_URL.format(patch=patch + '.1' if patch and patch.count('.') == 1 else patch)
        raw = _uggg_http_get(url)
        data = json.loads(raw)
        return {int(k): v['name'] for k, v in data.get('data', {}).items()}
    except Exception:
        return {}


def _uggg_fetch_ddragon_runes(patch):
    """Return {rune_id: name} from DDragon runesReforged.json."""
    try:
        url = _DDRAGON_RUNE_URL.format(patch=patch + '.1' if patch and patch.count('.') == 1 else patch)
        raw = _uggg_http_get(url)
        trees = json.loads(raw)
        runes = {}
        for tree in trees:
            runes[tree['id']] = tree['name']
            for row in tree.get('slots', []):
                for r in row.get('runes', []):
                    runes[r['id']] = r['name']
        return runes
    except Exception:
        return {}


def _uggg_parse_stats(raw_json, item_names, rune_names):
    """Extract human-readable build data from U.GG stats2 JSON.
    Tries position 1 (top/primary) sub-key 1 first; scans others on failure."""
    try:
        d = json.loads(raw_json)
    except Exception:
        return None

    def _read_entry(entry):
        if not isinstance(entry, list) or len(entry) < 5:
            return None
        rune_section = entry[0]
        spell_section = entry[1]
        start_section = entry[2]
        core_section = entry[3]
        skill_section = entry[4]
        shard_section = entry[8] if len(entry) > 8 else []

        # Runes: [count, total, primary_tree_id, secondary_tree_id, [rune_ids]]
        primary_tree = rune_names.get(rune_section[2], f'#{rune_section[2]}') if len(rune_section) > 2 else ''
        secondary_tree = rune_names.get(rune_section[3], f'#{rune_section[3]}') if len(rune_section) > 3 else ''
        rune_ids = rune_section[4] if len(rune_section) > 4 else []
        rune_list = [rune_names.get(r, f'#{r}') for r in rune_ids if isinstance(r, int)]

        # Spells
        spell_ids = spell_section[2] if len(spell_section) > 2 else []
        spells = [_SUMM_SPELL_IDS.get(s, f'#{s}') for s in spell_ids]

        # Starting items
        start_ids = start_section[2] if len(start_section) > 2 else []
        start_items = [item_names.get(s, f'#{s}') for s in start_ids if isinstance(s, int)]

        # Core items (usually 3)
        core_ids = core_section[2] if len(core_section) > 2 else []
        core_items = [item_names.get(c, f'#{c}') for c in core_ids if isinstance(c, int)]

        # Skill order
        skill_seq = skill_section[2] if len(skill_section) > 2 else []
        max_order = skill_section[3] if len(skill_section) > 3 else ''
        first3 = '→'.join(skill_seq[:3]) if skill_seq else ''

        # Stat shards
        shard_ids = shard_section[2] if len(shard_section) > 2 else []
        shards = [_STAT_SHARD_IDS.get(str(s), f'#{s}') for s in shard_ids]

        if not core_items:
            return None
        return {
            'primary_tree': primary_tree,
            'secondary_tree': secondary_tree,
            'runes': rune_list,
            'spells': spells,
            'start_items': start_items,
            'core_items': core_items,
            'first3_skills': first3,
            'max_order': max_order,
            'shards': shards,
        }

    # Try positions 1-5, sub-keys 1-3 in order
    for pos_key in ('1', '2', '3', '4', '5'):
        pos = d.get(pos_key, {})
        for sub_key in sorted(pos.keys(), key=lambda x: int(x)):
            inner = pos[sub_key]
            if not isinstance(inner, dict):
                continue
            for ik, entries in inner.items():
                if not isinstance(entries, list):
                    continue
                for e in entries:
                    result = _read_entry(e)
                    if result:
                        return result
    return None


def _uggg_call_haiku(champ_display, champ_class, stats, patch, api_key, item_names=None):
    """Call Haiku to format a build.md and playbook.md from U.GG stats data.
    Returns {'build_md': str, 'playbook_md': str} or None."""
    try:
        import anthropic as _ant
    except ImportError:
        return None
    try:
        client = _ant.Anthropic(api_key=api_key)
        stats_text = (
            f"Core items (first 3 recommended): {', '.join(stats['core_items'])}\n"
            f"Starting items: {', '.join(stats['start_items'])}\n"
            f"Rune tree: {stats['primary_tree']} (primary) / {stats['secondary_tree']} (secondary)\n"
            f"Runes: {', '.join(stats['runes'])}\n"
            f"Summoner spells: {', '.join(stats['spells'])}\n"
            f"Skill first 3 levels: {stats['first3_skills']}\n"
            f"Max order: {stats['max_order']}\n"
            f"Stat shards: {', '.join(stats['shards'])}\n"
        )
        valid_names_line = ''
        if item_names:
            valid = sorted({n for n in item_names.values() if n}, key=str.lower)
            valid_names_line = f'\nVALID ITEM NAMES (use ONLY names from this list):\n{", ".join(valid)}\n'
        build_prompt = f"""\
Write {champ_display}/build.md for League of Legends patch {patch}.
Champion role: {champ_class}. Source: U.GG ranked solo queue.

U.GG data:
{stats_text}{valid_names_line}
The core items list has 3 items. Fill in 3 more realistic items for slots 4-6 based on your\
 knowledge of {champ_display}'s current meta builds.

Output ONLY the markdown below. No preamble. No explanations. Use EXACTLY these section headers.

# {champ_display} — Build

## Summoner spells
(one line)

## Runes
(keystone, primary path, secondary path, stat shards — each on its own line)

## Starting items
(one line)

## Core build

### Standard
1. item
2. item
3. item
4. item
5. item
6. item

### vs Heavy AP
(swap one item for MR, number the full 6)

### vs Heavy AD
(swap one item for armor, number the full 6)

## Situational item swaps
(4-6 lines, format exactly: - New Item over Old Item — when/why)

## Skill order
(first 3 levels + max order)
"""
        build_resp = client.messages.create(
            model='claude-haiku-4-5-20251001',
            max_tokens=1200,
            messages=[{'role': 'user', 'content': build_prompt}],
        )
        build_md = (build_resp.content[0].text or '').strip()

        playbook_prompt = f"""\
Write {champ_display}/playbook.md for League of Legends patch {patch}.
Champion role: {champ_class}. Keep it brief — this is a starter scaffold.

Output ONLY the markdown. No preamble. Use EXACTLY these section headers.

# {champ_display} — Playbook

## Early game
(2-3 bullet points)

## Mid game
(2-3 bullet points)

## Late game
(2-3 bullet points)

## Teamfighting
(2-3 bullet points)

## Win conditions
(2-3 bullet points — when does {champ_display} win the game?)

## Side selection
(1-2 sentences — split push vs group?)
"""
        play_resp = client.messages.create(
            model='claude-haiku-4-5-20251001',
            max_tokens=800,
            messages=[{'role': 'user', 'content': playbook_prompt}],
        )
        playbook_md = (play_resp.content[0].text or '').strip()
        return {'build_md': build_md, 'playbook_md': playbook_md}
    except Exception as exc:
        print(f'  (Haiku call failed: {exc})', file=sys.stderr)
        return None


def scaffold_champ(name, source_url, current_patch):
    folder_name = normalize(name)
    if not folder_name:
        print(f'invalid champion name: {name!r}', file=sys.stderr)
        sys.exit(1)
    folder = LEEG_ROOT / folder_name
    if folder.exists():
        print(f'{folder} already exists', file=sys.stderr)
        sys.exit(1)
    display = name.strip().title()
    folder.mkdir()
    print(f'scaffold: {folder_name}/')

    build_text = None
    playbook_text = None
    build_source_label = None

    if not source_url:
        api_key = os.environ.get('ANTHROPIC_API_KEY', '')
        print('  fetching U.GG build data...', end=' ', flush=True)
        try:
            champ_id = _uggg_fetch_champ_id(name)
            if champ_id is None:
                raise ValueError(f'champion {name!r} not found in CDragon index')
            patch_slug = (current_patch or '').replace('.', '_')
            raw = _uggg_http_get(
                _UGGG_STATS_URL.format(patch_slug=patch_slug, champ_id=champ_id),
                timeout=15,
            )
            item_names = _uggg_fetch_ddragon_items(current_patch or '')
            rune_names = _uggg_fetch_ddragon_runes(current_patch or '')
            stats = _uggg_parse_stats(raw, item_names, rune_names)
            if stats is None:
                raise ValueError('could not parse build data from U.GG response')
            print('done')
            if api_key:
                print('  generating build.md + playbook.md via Haiku...', end=' ', flush=True)
                champ_class = _player_class(name)
                generated = _uggg_call_haiku(display, champ_class, stats, current_patch or '?', api_key, item_names=item_names)
                if generated:
                    build_text = generated['build_md']
                    playbook_text = generated['playbook_md']
                    build_source_label = f'U.GG {current_patch}, ranked solo'
                    print('done')
                else:
                    print('failed — writing blank template')
            else:
                print('  (no ANTHROPIC_API_KEY — writing blank template with raw U.GG item names)')
                core_list = '\n'.join(f'{i+1}. {item}' for i, item in enumerate(stats['core_items']))
                build_text = (
                    _TEMPLATE_BUILD.format(display=display)
                    + f'\n<!-- U.GG core: {", ".join(stats["core_items"])} -->'
                )
        except Exception as exc:
            print(f'failed ({exc}) — writing blank template')

    (folder / 'README.md').write_text(_TEMPLATE_README.format(display=display))
    (folder / 'playbook.md').write_text(playbook_text or _TEMPLATE_PLAYBOOK.format(display=display))
    (folder / 'matchups.md').write_text(_TEMPLATE_MATCHUPS.format(display=display))
    (folder / 'build.md').write_text(build_text or _TEMPLATE_BUILD.format(display=display))
    write_meta(folder_name, {
        'source_url': source_url or '',
        'source_last_modified': None,
        'patch_reviewed': current_patch,
        'last_refreshed_at': None,
    })
    if build_source_label:
        print(f'  → build.md ({build_source_label})')
    else:
        print(f'  → build.md (blank template)')
    print(f'  → playbook.md ({("starter — fill in laning section") if playbook_text else "blank template"})')
    print(f'  → matchups.md (blank — MatchupDB fills on first game)')
    print(f'  → meta.json (patch {current_patch or "unknown"})')
    print(f'  edit build.md / matchups.md / playbook.md to curate further')


# ─── LCU API (champ select / lobby) ─────────────────────────────────────────

def find_lockfile(explicit=None):
    if explicit:
        p = Path(explicit)
        return p if p.exists() else None
    candidates = []
    for letter in 'cd':  # covers the vast majority of Windows installs
        base = f'/mnt/{letter}'
        candidates.extend([
            Path(base) / 'Riot Games/League of Legends/lockfile',
            Path(base) / 'Program Files/Riot Games/League of Legends/lockfile',
            Path(base) / 'Program Files (x86)/Riot Games/League of Legends/lockfile',
        ])
    for p in candidates:
        try:
            if p.exists():
                return p
        except OSError:
            continue
    return None


def parse_lockfile(p):
    try:
        text = p.read_text().strip()
    except OSError:
        return None
    parts = text.split(':')
    if len(parts) < 5:
        return None
    return {
        'name': parts[0],
        'pid': parts[1],
        'port': int(parts[2]),
        'password': parts[3],
        'protocol': parts[4],
    }


_WIN_CURL = '/mnt/c/Windows/System32/curl.exe'
_lcu_via_windows = False  # set once Windows curl.exe worked and the direct hosts didn't


def _lcu_get_windows(lockinfo, path):
    """WSL2 on Win10 can't reach the client's API (random port, no portproxy), but a
    Windows exe started from WSL runs on the Windows side: curl.exe reaches 127.0.0.1
    there (~0.15s). Password goes in through stdin, not argv."""
    try:
        r = subprocess.run([_WIN_CURL, '-skf', '--max-time', '2', '-K', '-',
                            f'https://127.0.0.1:{lockinfo["port"]}{path}'],
                           input=f'user = "riot:{lockinfo["password"]}"\n', capture_output=True,
                           text=True, timeout=4, cwd='/mnt/c')
        return json.loads(r.stdout) if r.returncode == 0 and r.stdout else None
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None


def lcu_get(lockinfo, path, hosts):
    global _lcu_via_windows
    if _lcu_via_windows:
        return _lcu_get_windows(lockinfo, path)
    auth = base64.b64encode(f'riot:{lockinfo["password"]}'.encode()).decode()
    for h in hosts:
        url = f'https://{h}:{lockinfo["port"]}{path}'
        req = urllib.request.Request(url, headers={'Authorization': f'Basic {auth}'})
        try:
            with urllib.request.urlopen(req, context=SSL_CTX, timeout=2) as resp:
                return json.loads(resp.read())
        except (URLError, ConnectionError, TimeoutError, json.JSONDecodeError):
            continue
    if os.path.exists(_WIN_CURL):
        # Probe a path that always answers while the client is up, so a 404
        # (not in champ select) doesn't hide that the route works.
        if _lcu_get_windows(lockinfo, '/lol-gameflow/v1/gameflow-phase') is not None:
            _lcu_via_windows = True
            log.info('lcu: reaching the client through Windows curl.exe')
            return _lcu_get_windows(lockinfo, path)
    return None


def fetch_champ_select(lockinfo, hosts):
    """Returns the champ select session, or None if not in champ select."""
    return lcu_get(lockinfo, '/lol-champ-select/v1/session', hosts)


def matchup_context(available, champ_index):
    """Per player champion folder: build.md items, never-buy list, rune page names, and the
    player's own matchup notes, keyed by normalized display name (MatchupDB.context)."""
    names = list((champ_index or {}).values())
    by_norm = {normalize(n): n for n in names}
    out, cache = {}, {}
    for folder in available:
        disp = by_norm.get(normalize(folder)) or next(
            (n for n in names if CHAMP_ALIASES.get(normalize(n)) == folder), None)
        if not disp:
            continue
        cd = load_champ_data(folder, cache)
        build_md = LEEG_ROOT / folder / 'build.md'
        never = []
        if build_md.exists():
            m = re.search(r'^## Do NOT buy\s*\n(.*?)(?=^## |\Z)', build_md.read_text(), re.M | re.S)
            if m:
                never = [re.sub(r'\s+[—-].*$', '', ln.strip('- ').strip()) for ln in m.group(1).splitlines()
                         if ln.strip().startswith('-')]
        notes = {}
        for k, entry in (cd.get('matchups') or {}).items():
            body = entry[1] if isinstance(entry, (list, tuple)) and len(entry) > 1 else ''
            if body:
                notes[k] = re.sub(r'\s+', ' ', body).strip()[:600]
        out[normalize(disp)] = {'items': sorted(cd.get('item_pool') or []), 'never': never,
                                'runes': [r.get('name', '') for r in cd.get('runes') or [] if r.get('name')],
                                'notes': notes}
    return out


def build_notes(only=None, workers=6):
    """--build-notes: generate every missing/stale ChampDB note and MatchupDB pair
    (each champion folder vs every champion) now instead of on first sight in a game."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    coach = Coach()
    if not coach.enabled:
        print(f'coach disabled — {coach.error_msg}', file=sys.stderr)
        return
    champ_index, _ = fetch_champion_index()
    if not champ_index:
        print('could not load the champion list (CommunityDragon)', file=sys.stderr)
        return
    set_web_champ_index(champ_index)
    patch = fetch_current_patch()
    global _kit_db
    _kit_db = KitDB(patch=patch)
    item_index = fetch_item_index()
    set_removed_items(item_index)
    cdb = ChampDB(client=coach.client, patch=patch, kit_db=_kit_db)
    mdb = MatchupDB(client=coach.client, patch=patch, kit_db=_kit_db)
    mdb.context = matchup_context(available_champs(), champ_index)
    names = sorted(champ_index.values())
    by_norm = {normalize(n): n for n in names}
    players = []
    for folder in available_champs():
        if only and normalize(folder) not in {normalize(o) for o in only}:
            continue
        disp = by_norm.get(normalize(folder)) or next(
            (n for n in names if CHAMP_ALIASES.get(normalize(n)) == folder), None)
        if disp:
            players.append(disp)
    jobs = [('champ', n, None) for n in names if note_needed(cdb._notes.get(normalize(n)), patch)]
    for pl in players:
        jobs += [('pair', pl, n) for n in names
                 if n != pl and note_needed(mdb._notes.get(mdb._key(pl, n)), patch)]
    print(f'leeg notes · patch {patch} · players: {", ".join(players) or "none"} · '
          f'{sum(j[0] == "champ" for j in jobs)} champion note(s) + '
          f'{sum(j[0] == "pair" for j in jobs)} matchup pair(s) to generate', flush=True)

    def run(job):
        kind, a, b = job
        if kind == 'champ':
            key = normalize(a)
            cdb._generate(a, key)
            return cdb.get_note(a) is not None
        mdb._generate(a, b, mdb._key(a, b))
        return mdb.get_note(a, b) is not None

    done, todo = 0, jobs
    for attempt in range(3):  # failures are mostly timeouts or notes rejected by the validators
        if not todo:
            break
        if attempt:
            print(f'  retrying {len(todo)} failed', flush=True)
        retry = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(run, j): j for j in todo}
            for n, fut in enumerate(as_completed(futs), 1):
                if fut.result():
                    done += 1
                else:
                    retry.append(futs[fut])
                if n % 50 == 0 or n == len(todo):
                    print(f'  {n}/{len(todo)}  ({len(retry)} failed)', flush=True)
        todo = retry
    failed = len(todo)
    print(f'leeg notes · {done} generated, {failed} failed (rerun --build-notes to retry). '
          f'Cached: {len(cdb._notes)} champion notes, {len(mdb._notes)} pairs.')


def show_matchup_notes(player_champ):
    """Pretty-print all cached MatchupDB pair notes for a given player champion.
    Reads the on-disk cache directly — no API calls. Useful for offline review."""
    path = DATA_DIR / 'matchup_notes.json'
    if not path.exists():
        print(f'No cache file at {path} — run a game first to populate it.')
        return
    try:
        data = json.loads(path.read_text())
    except Exception as ex:
        print(f'Failed to read {path}: {ex}', file=sys.stderr)
        return
    pairs = data.get('pairs', {})
    p_norm = normalize(player_champ)
    if not p_norm:
        print(f'Invalid champion name: {player_champ!r}', file=sys.stderr)
        return
    sep = MatchupDB._SEP
    matches = sorted(
        (k, v) for k, v in pairs.items()
        if k.startswith(p_norm + sep)
    )
    if not matches:
        print(f'No cached pair notes for {player_champ!r} (looked for keys starting with {p_norm}{sep}).')
        print(f'Cache holds {len(pairs)} total pair(s).')
        return
    p_disp = matches[0][1].get('player_display') or player_champ
    print(f'{BOLD}{p_disp} — {len(matches)} cached matchup pair(s){RESET}')
    print('─' * 60)
    for key, entry in matches:
        e_disp = entry.get('enemy_display') or key.split(sep)[-1]
        patch = entry.get('patch', '?')
        gen = entry.get('generated_at', '?')
        print(f'\n{BOLD}{e_disp}{RESET}  {DIM}(patch {patch} · generated {gen}){RESET}')
        print(entry.get('notes', '(empty)'))


def sync_champ_constants():
    """Print a patch-sync diff: champs missing from CHAMP_DAMAGE or CHAMP_THREAT_TAGS.
    Fetches the live champion list from CDragon; no game session required."""
    print('leeg sync-champ-constants · fetching champion index from CDragon...')
    champ_index, champ_aliases = fetch_champion_index()
    if not champ_index:
        print('ERROR: could not fetch champion index from CDragon', file=sys.stderr)
        sys.exit(1)
    print(f'  {len(champ_index)} champions found\n')

    norms = sorted({normalize(a) for a in champ_aliases if normalize(a)})

    # 1. Champs the Live API may surface that aren't in CHAMP_DAMAGE
    unclassified = [n for n in norms if n not in CHAMP_DAMAGE]
    print(f'── Missing from CHAMP_DAMAGE ({len(unclassified)}) ──')
    if unclassified:
        print('  Add each to _AD, _AP, or _MIXED in live.py (~L68):')
        kinds = {'kMagic': 'AP', 'kPhysical': 'AD', 'kMixed': 'Mixed'}
        try:
            ids = {normalize(c.get('alias')): c.get('id') for c in _cdragon_get(CHAMPION_INDEX_URL)}
        except Exception:
            ids = {}
        for c in unclassified:
            try:
                info = _cdragon_get(CHAMPION_INDEX_URL.replace('champion-summary.json', f'champions/{ids[c]}.json'))
                hint = f"CDragon says {kinds.get((info.get('tacticalInfo') or {}).get('damageType'), '?')} · {'/'.join(info.get('roles') or [])}"
            except Exception:
                hint = 'TODO: AD / AP / Mixed?'
            print(f'    {c}  # {hint}')
    else:
        print('  (up to date)')

    # 2. In CHAMP_DAMAGE but missing from CHAMP_THREAT_TAGS
    untagged = sorted(c for c in CHAMP_DAMAGE if c not in CHAMP_THREAT_TAGS)
    print(f'\n── In CHAMP_DAMAGE, no threat tag ({len(untagged)}) ──')
    if untagged:
        print('  Add to _HEALING/_HARD_CC/_ATTACK_SPEED/_TANK/_ASSASSIN/_CRIT in live.py (~L97):')
        for c in untagged:
            print(f'    {c}')
    else:
        print('  (up to date)')

    # 3. Alias-form gaps (must appear in both forms for Live API consistency)
    gaps = []
    for a, b in ALIAS_PAIRS:
        for label, src in (('CHAMP_DAMAGE', CHAMP_DAMAGE), ('CHAMP_THREAT_TAGS', CHAMP_THREAT_TAGS)):
            in_a, in_b = (a in src), (b in src)
            if in_a != in_b:
                present, missing = (a, b) if in_a else (b, a)
                gaps.append(f'  {missing} (alias of {present}, missing from {label})')
    print(f'\n── Alias-form gaps ({len(gaps)}) ──')
    if gaps:
        for g in gaps:
            print(g)
    else:
        print('  (up to date)')


# ─── rendering ──────────────────────────────────────────────────────────────

CLEAR = '\033[2J\033[H'


def header_line(title):
    return f'{BOLD}{title}{RESET}\n' + '━' * min(72, len(title) + 8) + '\n\n'


def format_build_line(profile, build_pick, breakdown=''):
    """One-line build/comp summary. Empty string if not enough info."""
    if not profile or profile[3] == 0:
        return ''
    label, ap, ad, known, overrides = profile
    quals = []
    if known < 5:
        quals.append(f'{known} known')
    if overrides:
        quals.append(f'{overrides} from items')
    qualifier = f' · {" · ".join(quals)}' if quals else ''
    label_color = TIER_COLOR['Major'] if label != 'Standard' else DIM
    line = f'{DIM}comp:{RESET} {label_color}{label}{RESET} ({breakdown or f"{ap:g} AP / {ad:g} AD"}{qualifier})'
    if build_pick:
        heading, body = build_pick
        path = build_path_summary(body)
        line += f'\n{DIM}build:{RESET} {BOLD}{heading}{RESET}'
        if path:
            line += f' — {path}'
    return line + '\n\n'


def render_matchup(name, pos, tier, body, max_chars, marker='', extras=''):
    color = TIER_COLOR.get(tier or 'Tiny', '')
    line = f'{color}[{tier or "?"}]{RESET} {BOLD}{name}{RESET}'
    if pos:
        line += f'  ({pos.lower()})'
    if extras:
        line += f'  {DIM}{extras}{RESET}'
    if marker:
        line += f'  {color}{marker}{RESET}'
    # Wrap to terminal width so long notes don't get cut off. max_chars caps
    # the wrap width when the terminal is wider than expected; falls back to
    # max_chars when terminal size detection fails.
    try:
        term_width = shutil.get_terminal_size((80, 24)).columns
    except Exception:
        term_width = 80
    width = max(40, min(max_chars, term_width - 2))
    out = [line + '\n']
    if body:
        for body_line in body.split('\n'):
            for wrapped in wrap_line(body_line, width):
                out.append(wrapped + '\n')
    out.append('\n')
    return ''.join(out)


def render_in_game(data, matchups, host, max_chars, champ_folder, profile=None, build_pick=None, coach=None, item_index=None, champ_db=None, swaps=None, win_condition=None, side_selection=None, matchup_db=None, item_pool=None, build_variants=None):
    your_champ, enemies, me = find_active_team(data)
    ev = parse_events(data)
    game_time = int((data.get('gameData') or {}).get('gameTime', 0))
    mins, secs = divmod(game_time, 60)
    is_aram = (data.get('gameData') or {}).get('gameMode', '').upper() == 'ARAM'
    timers = {} if is_aram else objective_timers(game_time, ev)
    committed_items = None
    if coach is not None:
        with coach.lock:
            if coach.committed_build:
                committed_items = list(coach.committed_build.get('items') or [])

    if champ_db is not None:
        for e in enemies:
            name = e.get('championName', '')
            if name:
                champ_db.ensure_note_async(name)
    if _kit_db is not None:
        for e in enemies:
            _kit_db.ensure_async(e.get('championName', ''))

    if matchup_db is not None and your_champ:
        for e in enemies:
            name = e.get('championName', '')
            if name:
                matchup_db.ensure_note_async(your_champ, name)

    _log_my_spells(me, game_time)
    if coach is not None:
        with coach.lock:
            update_fed_latch(coach.fed_latch, enemies, game_time, item_index)
            fed_latch = set(coach.fed_latch)
        trigger = coach.maybe_trigger(ev, me, enemies, timers, game_time, champ_folder)
        if trigger:
            with coach.lock:
                recent_snapshot = list(coach.recent_responses)
                committed_snapshot = dict(coach.committed_build) if coach.committed_build else None
            team_threats = compute_team_threats(enemies, item_index)
            players = data.get('allPlayers') or []
            phase = compute_phase(game_time, players, ev)
            gold_lead = compute_gold_lead(me.get('team') if me else None, players, item_index)
            _prof_label, _ap, _ad, *_ = profile if profile else ('Standard', 0, 0, 0, 0)
            active_swaps = filter_swaps(swaps or [], enemies, _ap, _ad, (me.get('position') or '').upper(),
                                        game_time, item_index, fed_latch)
            # Boots already bought: a boots swap would mean selling them, so don't offer
            # it. keep_owned_boots (after the validators) is the backstop.
            _my_boots = {normalize((i or {}).get('displayName', '')) for i in (me.get('items') or [])} & _BOOTS_NORMS
            if _my_boots:
                active_swaps = [s for s in active_swaps
                                if normalize(s[0]) not in _BOOTS_NORMS or normalize(s[0]) in _my_boots]
            # A swap item is gated only if no active rule also offers it (Unending Despair has two).
            _active_norms = {normalize(s[0]) for s in active_swaps}
            gated_swaps = [(n, o) for n, o, _c in (swaps or []) if normalize(n) not in _active_norms]
            user_msg = build_coach_message(
                data, me, enemies, ev, timers, profile, build_pick, trigger,
                recent_responses=recent_snapshot,
                committed_build=committed_snapshot,
                item_index=item_index,
                champ_db=champ_db,
                is_aram=is_aram,
                team_threats=team_threats,
                swaps=active_swaps,
                gated_items={normalize(n) for n, _o in gated_swaps},
                matchups=matchups,
                phase=phase,
                gold_lead=gold_lead,
                win_condition=win_condition,
                side_selection=side_selection,
                matchup_db=matchup_db,
                item_pool=item_pool,
                your_champ=your_champ,
                emax_champs=coach._emax_champs,
            )
            priority_for_validator = compute_priority_enemies(me, enemies, item_index) if me else []
            _council = compute_build_council(
                priority_for_validator, item_index, active_swaps, _player_class(your_champ or ''),
                item_pool, {normalize(n) for n, _o in gated_swaps},
            ) if (priority_for_validator and item_index) else []
            _states = {normalize(e.get('championName') or ''): _enemy_threat_state(e, game_time, enemies, item_index)
                       for _r, e in priority_for_validator}
            offered_counters = [c['item'] for entry in _council
                                if _states.get(normalize(entry['enemy'])) in ('SNOWBALLING', 'AHEAD')
                                for c in entry['counters']]
            priority_names = [e.get('championName') for _r, e in priority_for_validator if e.get('championName')]
            for _e in enemies:
                _ename = _e.get('championName', '?')
                _eitems = [it.get('displayName', '?') for it in (_e.get('items') or [])]
                log.info('  enemy: %s items=%s', _ename, _eitems or ['none'])
            coach.request_async(
                trigger, champ_folder, user_msg, game_time,
                build_pick=build_pick,
                my_items=(me.get('items') or []) if me else [],
                item_index=item_index,
                current_gold=int((data.get('activePlayer') or {}).get('currentGold') or 0),
                priority_enemy_names=priority_names,
                comp_kinds=enemy_damage_kinds(enemies, item_index),
                player_class=_player_class(your_champ or ''),
                ap_count=_ap,
                gated_swaps=gated_swaps,
                swap_pairs=[(n, o) for n, o, _c in (swaps or [])],
                playstyles=allowed_playstyles(build_variants, enemies, game_time, item_index, fed_latch),
                offered_counters=offered_counters,
            )

    mode_label = 'ARAM' if is_aram else 'IN GAME'
    if champ_folder and is_synthetic_folder(champ_folder):
        notes_label = f'notes: generic {synthetic_class_from_folder(champ_folder)}'
    elif champ_folder:
        notes_label = f'notes: {champ_folder}'
    else:
        notes_label = 'no notes'
    out = [CLEAR]
    out.append(header_line(f'leeg live · {mode_label} · {your_champ or "?"} · {mins}:{secs:02d} · {host} · {notes_label}'))

    if me:
        my_scores = me.get('scores') or {}
        my_gold = int((data.get('activePlayer') or {}).get('currentGold') or 0)
        my_items_count = len([i for i in (me.get('items') or []) if (i or {}).get('itemID')])
        out.append(
            f'{DIM}you:{RESET} {me.get("championName") or "?"} lvl {me.get("level", "?")} · '
            f'{my_scores.get("kills",0)}/{my_scores.get("deaths",0)}/{my_scores.get("assists",0)} · '
            f'{my_scores.get("creepScore",0)}cs · {BOLD}{my_gold}g{RESET} · {my_items_count} items\n\n'
        )

    if your_champ and champ_folder and is_synthetic_folder(champ_folder):
        out.append(f'{DIM}NOTE: using generic {synthetic_class_from_folder(champ_folder)} template — run --add-champ {your_champ} to curate{RESET}\n\n')
    elif your_champ and not champ_folder:
        out.append(f'{TIER_COLOR["Major"]}NOTE: no matchup notes for {your_champ} (add leeg/<champ>/matchups.md){RESET}\n\n')

    # Screen shows build + objectives only. Matchup notes, events and comp
    # signals still feed the coach via build_coach_message.
    if coach is not None:
        with coach.lock:
            if coach.error_msg and coach.client is None:
                out.append(f'{TIER_COLOR["Major"]}coach disabled: {coach.error_msg}{RESET}\n\n')
            elif coach.last_bullets:
                out.append(f'{DIM}coach:{RESET} {coach.last_bullets[0]}\n\n')
        coach_build_line = coach.live_build_line((me.get('items') if me else None) or [])
    else:
        coach_build_line = ''

    out.append(format_build_line(profile, build_pick, comp_breakdown(enemies, item_index)))
    if coach_build_line:
        out.append(coach_build_line)

    if me and item_index and (build_pick or committed_items):
        current_gold = int((data.get('activePlayer') or {}).get('currentGold') or 0)
        hint = _next_buy_hint(me, build_pick, item_index, current_gold, committed_items=committed_items)
        if hint:
            color = TIER_COLOR['Major'] if hint.startswith('BACK') else TIER_COLOR['Even']
            out.append(f'{color}▶ {hint}{RESET}\n\n')

    if not is_aram:
        def _obj(t):
            if t == 0:
                return f'{TIER_COLOR["Major"]}UP{RESET}'
            if t is not None and t <= 60:
                return f'{TIER_COLOR["Major"]}{fmt_mmss(t)}{RESET}'
            return fmt_mmss(t)
        obj_line = f'{DIM}objectives:{RESET} drake {_obj(timers.get("drake"))}  ·  baron {_obj(timers.get("baron"))}'
        if ev['drakes']:
            obj_line += f'  ·  drakes: {len(ev["drakes"])}'
        if ev['barons']:
            obj_line += f'  ·  baron taken x{len(ev["barons"])}'
        if ev['grubs']:
            obj_line += f'  ·  grubs: {ev["grubs"]}'
        your_gold, enemy_gold = compute_gold_lead(me.get('team') if me else None, data.get('allPlayers') or [], item_index)
        if your_gold or enemy_gold:
            lead = your_gold - enemy_gold
            lead_color = TIER_COLOR['Even'] if lead >= 0 else TIER_COLOR['Major']
            obj_line += f'  ·  gold {lead_color}{lead / 1000:+.1f}k{RESET}'
        out.append(obj_line + '\n')

    dead = sorted(
        (int(e.get('respawnTimer') or 0), e.get('championName', '?'))
        for e in enemies if e.get('isDead')
    )
    if dead:
        out.append(f'{TIER_COLOR["Major"]}enemies dead:{RESET} ' + ', '.join(f'{n} {t}s' for t, n in dead) + '\n')

    try:
        set_web_state(web_game_state(data, your_champ, me, enemies, ev, timers, game_time, is_aram, profile,
                                     build_pick, coach, item_index, committed_items, champ_folder,
                                     matchups, matchup_db, win_condition))
    except Exception as e:  # the page must never break the terminal loop
        log.error('web state: %s: %s', type(e).__name__, e)
    return ''.join(out)


def render_champ_select(session, champ_index, matchups, max_chars, champ_folder, profile=None, build_pick=None):
    out = [CLEAR]

    timer = session.get('timer') or {}
    phase = timer.get('phase', '?')
    notes_label = f'notes: {champ_folder}' if champ_folder else 'no notes'
    out.append(header_line(f'leeg live · CHAMP SELECT · {phase} · {notes_label}'))

    out.append(format_build_line(profile, build_pick))

    bans = session.get('bans') or {}
    my_bans = [champ_index.get(b.get('championId', 0), '?') for b in bans.get('myTeamBans', []) if b.get('championId')]
    their_bans = [champ_index.get(b.get('championId', 0), '?') for b in bans.get('theirTeamBans', []) if b.get('championId')]
    if my_bans or their_bans:
        out.append(f'{BOLD}Bans{RESET}  ')
        out.append(f'you: {", ".join(my_bans) or "—"}  ·  them: {", ".join(their_bans) or "—"}\n\n')

    my_cell = session.get('localPlayerCellId', -1)
    my_team = session.get('myTeam') or []
    my_pos = None
    my_champ_id = None
    for p in my_team:
        if p.get('cellId') == my_cell:
            my_pos = (p.get('assignedPosition') or '').lower() or None
            my_champ_id = p.get('championId') or p.get('championPickIntent') or 0
            break

    my_champ_name = champ_index.get(my_champ_id, '?') if my_champ_id else '?'
    out.append(f'{BOLD}You:{RESET} {my_champ_name}')
    if my_pos:
        out.append(f' ({my_pos})')
    out.append('\n\n')

    if my_champ_id and my_champ_name != '?' and not champ_folder:
        out.append(f'{TIER_COLOR["Major"]}NOTE: no matchup notes for {my_champ_name} (add leeg/<champ>/matchups.md){RESET}\n\n')

    their_team = session.get('theirTeam') or []
    visible = [p for p in their_team if (p.get('championId') or 0) > 0]

    if not visible:
        out.append(f'{DIM}Enemy picks not visible yet (waiting for them to lock in){RESET}\n')
        return ''.join(out)

    def sort_key(p):
        cid = p.get('championId') or 0
        name = champ_index.get(cid, '')
        entry = matchups.get(normalize(name))
        return TIER_ORDER.get(entry[2] if entry else 'Tiny', 99)

    for p in sorted(visible, key=sort_key):
        cid = p.get('championId') or 0
        name = champ_index.get(cid, f'#{cid}')
        pos = (p.get('assignedPosition') or '').lower()
        is_lane = bool(my_pos and pos == my_pos)
        marker = '← your lane' if is_lane else ''
        entry = matchups.get(normalize(name))
        if entry:
            disp, body, tier = entry
            out.append(render_matchup(disp, pos, tier, body, max_chars, marker=marker))
        else:
            out.append(render_matchup(name, pos, None, '', max_chars, marker=marker, extras='— no notes'))

    return ''.join(out)


def render_idle(hosts, lockfile, lockfile_size, available, override, last=None):
    out = [CLEAR]
    out.append(header_line('leeg live · WAITING'))
    if last:
        out.append(f'{BOLD}last game:{RESET} {last.get("result") or "?"} · {last.get("champ")} '
                   f'{last.get("k")}/{last.get("d")}/{last.get("a")} · {last.get("cs_min")} cs/min '
                   f'(target {CS_TARGET:g}) · review at http://localhost:{WEB_PORT}\n\n')
    if lockfile and lockfile_size:
        out.append('League client is running but no champ select / game session is active.\n\n')
    elif lockfile:
        out.append('Lockfile found but empty — the League client is closed.\n\n')
    else:
        out.append('League client not detected.\n\n')
    if override:
        out.append(f'{DIM}Notes override: --champ {override}{RESET}\n')
    else:
        out.append(f'{DIM}Notes: auto-detect from champ select / game (override with --champ){RESET}\n')
    out.append(f'{DIM}Available champ notes: {", ".join(available) or "(none)"}{RESET}\n')
    out.append(f'{DIM}Live Client API hosts: {", ".join(hosts)}{RESET}\n')
    out.append(f'{DIM}Lockfile: {lockfile or "(not found — pass --lockfile to override)"}{RESET}\n')
    out.append(f'{DIM}On WSL2: if the client is running but nothing connects, see README §\n')
    out.append(f'         "First-time setup (WSL2)". Win11 22H2+ uses mirrored networking;\n')
    out.append(f'         Win10 needs the netsh portproxy workaround.{RESET}\n')
    return ''.join(out)


# ─── main loop ──────────────────────────────────────────────────────────────

_INSTANCE_LOCK = DATA_DIR / '.live.lock'


# ─── local web page (second monitor) ────────────────────────────────────────
# The render functions publish a JSON snapshot of what the terminal shows; a
# stdlib HTTP thread serves tools/web.html + /state. Same minimal screen, icons
# instead of names. Bound to 127.0.0.1 — WSL2 forwards it to the Windows browser.

WEB_HTML = Path(__file__).resolve().parent / 'web.html'
WEB_PORT = 8765
_web_lock = threading.Lock()
_web_state = {'mode': 'idle', 'at': time.time()}
_web_champ_ids = {}  # normalized display name -> champion id (icons)
_web_coach = None     # set_web_coach: /state refreshes coach fields per request
_kit_db = None        # set in main; enemy cards read champion kits from it
_web_last_poll = 0.0  # last /state request: an already-open page reconnects within ~1s


def set_web_coach(coach):
    global _web_coach
    _web_coach = coach


def _coach_fields(coach):
    """Coach line fields, read live so a response shows the moment it lands, not on the next 3s render."""
    with coach.lock:
        return {'enabled': coach.client is not None,
                'error': coach.error_msg if coach.client is None else '',
                'bullet': coach.last_bullets[0] if coach.last_bullets else '',
                'glance': getattr(coach, 'last_glance', ''),
                'bullet_at': coach.last_response_at}


def set_web_state(state):
    global _web_state
    state['at'] = time.time()
    with _web_lock:
        _web_state = state


def set_web_champ_index(champ_index):
    _web_champ_ids.clear()
    _web_champ_ids.update({normalize(n): cid for cid, n in (champ_index or {}).items()})


def champ_splash_url(name):
    """Base-skin splash art from the kit cache (fetched in the background on first ask)."""
    if not _kit_db or not name:
        return ''
    kit = _kit_db.get_by_name(name)
    if not kit:
        _kit_db.ensure_async(name)
    return (kit or {}).get('splash', '')


DRAKE_NAMES = {'Fire': 'Infernal', 'Water': 'Ocean', 'Earth': 'Mountain', 'Air': 'Cloud',
               'Hextech': 'Hextech', 'Chemtech': 'Chemtech', 'Elder': 'Elder'}


def next_drake(data, ev, your_team):
    """Element of the next drake when it's knowable from the feed: from the third drake on,
    every elemental drake matches the rift (the third one's type); Elder once a team has soul."""
    yours, theirs = drakes_by_team(data, ev, your_team)
    if max(yours, theirs) >= 4:
        return 'Elder'
    elemental = [d for d in ev.get('drakes') or [] if d[1] != 'Elder']
    if len(elemental) >= 3:
        return DRAKE_NAMES.get(elemental[2][1], elemental[2][1])
    return None


def champ_icon_url(name):
    cid = _web_champ_ids.get(normalize(name or ''))
    return f'{CDRAGON_ASSET_BASE}v1/champion-icons/{cid}.png' if cid else ''


def _short_heading(h):
    """'Current build (author's go-to — fallback ...)' -> 'Current build'."""
    return re.sub(r'\s*\(.*?\)', '', h or '').strip() or (h or '')


def _web_items(names, owned_ids, item_index, inv=None):
    """[{name, icon, owned, next, cost}] for a build path; `next` marks the first un-owned
    item; with `inv` (owned_item_counter) cost is what's left after owned parts."""
    name_to_id = _build_name_to_id(item_index) if item_index else {}
    inv = inv.copy() if inv is not None else None
    out, next_set = [], False
    for n in names or []:
        iid = resolve_item_id(n, name_to_id) if name_to_id else None
        info = (item_index or {}).get(iid) or {}
        owned = bool(iid and iid in owned_ids)
        cost = info.get('cost', 0)
        if iid and inv is not None:
            if owned and inv.get(iid, 0) > 0:
                inv[iid] -= 1
            elif not owned:  # parts count toward the earliest item that uses them
                cost = item_remaining_cost(iid, inv, item_index)[0]
        full = info.get('cost', 0)
        out.append({'name': info.get('name', n), 'icon': info.get('icon', ''),
                    'cost': cost, 'full': full, 'owned': owned, 'next': not owned and not next_set,
                    'progress': round(1 - cost / full, 2) if not owned and full and cost < full else 0})
        next_set = next_set or not owned
    return out


_TRINKET_IDS = {3340, 3363, 3364, 3330}  # wards/lens: noise on enemy cards
_STATE_ORDER = {'SNOWBALLING': 0, 'AHEAD': 1, None: 2, 'BEHIND': 3}


_enemy_item_seen = {}   # (champion, item name) -> game time first seen; None = owned when leeg started
_enemy_item_clock = [0]
NEW_ITEM_WINDOW = 90     # seconds of game time a freshly finished enemy item stays highlighted


def _mark_enemy_items(name, items, game_time, priming):
    """First-seen game time per enemy legendary item (scoreboard-visible). Items already
    owned the first time leeg sees this game count as old, so a restart doesn't flash them all."""
    for it in items:
        if (it.get('cost') or 0) < LEGENDARY_MIN_COST:
            continue
        key = (name, it['name'])
        if key not in _enemy_item_seen:
            _enemy_item_seen[key] = None if (priming or game_time < 60) else game_time
        at = _enemy_item_seen[key]
        if at is not None and game_time - at <= NEW_ITEM_WINDOW:
            it['new_at'] = at


def web_enemy_cards(your_champ, me, enemies, game_time, item_index, matchups=None, matchup_db=None):
    """Per-enemy card data: scoreboard state (all client-visible), our threat read,
    the CDragon kit, and notes labeled by source. Lane opponent first, then threats."""
    golds = [_enemy_item_gold(e, item_index) for e in enemies]
    avg = sum(golds) / len(golds) if golds else 0
    my_pos = ((me or {}).get('position') or '').upper()
    if game_time < _enemy_item_clock[0] - 30:   # new game
        _enemy_item_seen.clear()
    priming = not _enemy_item_seen               # first look at this game: what they own now isn't "new"
    _enemy_item_clock[0] = game_time
    cards = []
    for e, gold in zip(enemies, golds):
        name = e.get('championName', '?')
        state = _enemy_threat_state(e, game_time, enemies, item_index)
        entry = (matchups or {}).get(normalize(name))
        sc = e.get('scores') or {}
        kind = classify_enemy(name, e.get('items') or [], item_index)
        items = []
        for it in e.get('items') or []:
            iid = (it or {}).get('itemID')
            if iid and iid not in _TRINKET_IDS:
                info = (item_index or {}).get(iid) or {}
                items.append({'name': info.get('name') or it.get('displayName', ''), 'icon': info.get('icon', ''),
                              'cost': info.get('cost', 0)})
        _mark_enemy_items(name, items, game_time, priming)
        cards.append({
            'name': name, 'icon': champ_icon_url(name), 'pos': (e.get('position') or '').lower(),
            'lane': bool(my_pos and (e.get('position') or '').upper() == my_pos),
            'level': e.get('level'), 'k': sc.get('kills', 0), 'd': sc.get('deaths', 0), 'a': sc.get('assists', 0),
            'cs': sc.get('creepScore', 0), 'gold': gold, 'items': items,
            'dead': bool(e.get('isDead')), 'respawn': int(e.get('respawnTimer') or 0),
            'state': state, 'low': is_low_threat(e, state, avg, item_index),
            'tags': enemy_threat_tags(e), 'kind': kind if kind in ('AP', 'AD', 'Tank', 'Mixed') else '',
            'tier': entry[2] if entry else None,
            'note_personal': entry[1] if entry else '',
            'note_auto': (matchup_db.get_note(your_champ, name) or '') if (matchup_db and your_champ) else '',
            'kit': _kit_db.get_by_name(name) if _kit_db else None,
        })
    cards.sort(key=lambda c: (not c['lane'], _STATE_ORDER.get(c['state'], 2), -c['gold']))
    return cards


def _plan_threats(enemies, item_index):
    """Team threat tags for the game plan. TANK only for tank-built enemies, matching the cards
    (an unbuilt Garen isn't a tank yet)."""
    tags = dict((compute_team_threats(enemies, item_index) or {}).get('tags', {}))
    if tags.get('TANK'):
        kinds = {e.get('championName'): classify_enemy(e.get('championName', ''), e.get('items') or [], item_index)
                 for e in enemies}
        tags['TANK'] = [n for n in tags['TANK'] if kinds.get(n) == 'Tank']
    return tags


def web_game_state(data, your_champ, me, enemies, ev, timers, game_time, is_aram, profile,
                   build_pick, coach, item_index, committed_items, champ_folder,
                   matchups=None, matchup_db=None, win_condition=''):
    owned_ids = {(i or {}).get('itemID') for i in ((me or {}).get('items') or []) if (i or {}).get('itemID')}
    inv = owned_item_counter((me or {}).get('items'))
    gold = int((data.get('activePlayer') or {}).get('currentGold') or 0)
    sc = (me or {}).get('scores') or {}
    coach_view = {'enabled': coach is not None and coach.client is not None, 'error': '', 'bullet': '',
                  'bullet_at': 0, 'live': None}
    if coach is not None:
        with coach.lock:
            coach_view['error'] = coach.error_msg if coach.client is None else ''
            coach_view['bullet'] = coach.last_bullets[0] if coach.last_bullets else ''
            coach_view['bullet_at'] = coach.last_response_at
            if coach.last_live_build:
                coach_view['live'] = {
                    'items': _web_items(coach.last_live_build, owned_ids, item_index, inv),
                    'diverged': coach.last_diverged, 'reason': coach.last_change_reason,
                }
    default = None
    if build_pick:
        path = [n.strip() for n in build_path_summary(build_pick[1]).split('·') if n.strip()]
        default = {'name': _short_heading(build_pick[0]), 'items': _web_items(path, owned_ids, item_index, inv)}
    hint = None
    if me and item_index and (build_pick or committed_items):
        h = _next_buy_hint(me, build_pick, item_index, gold, committed_items=committed_items)
        if h:
            hint = {'text': h, 'back': h.startswith('BACK')}
    lead = None
    if not is_aram and me:
        yg, eg = compute_gold_lead(me.get('team'), data.get('allPlayers') or [], item_index)
        if yg or eg:
            lead = yg - eg
    return {
        'mode': 'game', 'aram': is_aram, 'time': game_time, 'notes': champ_folder or '',
        'you': {'champ': your_champ or '?', 'icon': champ_icon_url(your_champ), 'splash': champ_splash_url(your_champ),
                'level': (me or {}).get('level'),
                'k': sc.get('kills', 0), 'd': sc.get('deaths', 0), 'a': sc.get('assists', 0),
                'cs': sc.get('creepScore', 0), 'gold': gold, 'dead': bool((me or {}).get('isDead')),
                'respawn': int((me or {}).get('respawnTimer') or 0),
                'killed_by': killed_by(data, ev, me) if me and me.get('isDead') else None},
        'laning_over': bool(first_turret(ev)),
        'moment': game_moment(data, ev, me, game_time),
        'coach': coach_view,
        'comp': {'label': profile[0], 'breakdown': comp_breakdown(enemies, item_index)} if profile and profile[3] else None,
        'build': default,
        'hint': hint,
        'cs_target': CS_TARGET,
        'objectives': None if is_aram else {
            'drake': timers.get('drake'), 'drake_next': next_drake(data, ev, (me or {}).get('team')), 'baron': timers.get('baron'),
            'drakes': dict(zip(('you', 'them'), drakes_by_team(data, ev, (me or {}).get('team')))),
            'barons': len(ev['barons']), 'grubs': ev['grubs'], 'gold_lead': lead,
            'lane': lane_gap(data, me), 'jungler': enemy_jungler_seen(data, ev, me)},
        'dead': sorted(({'name': e.get('championName', '?'), 'icon': champ_icon_url(e.get('championName')),
                         'respawn': int(e.get('respawnTimer') or 0)} for e in enemies if e.get('isDead')),
                       key=lambda x: x['respawn']),
        'enemies': web_enemy_cards(your_champ, me, enemies, game_time, item_index, matchups, matchup_db),
        'plan': {'win_condition': win_condition or '', 'threats': _plan_threats(enemies, item_index)},
    }


class _WebHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith('/state'):
            global _web_last_poll
            _web_last_poll = time.time()
            with _web_lock:
                st = _web_state
            if st.get('mode') == 'game' and st.get('coach') and _web_coach is not None:
                st = dict(st, coach=dict(st['coach'], **_coach_fields(_web_coach)))
            body = json.dumps(st).encode()
            ctype = 'application/json'
        elif self.path in ('/', '/index.html'):
            try:
                body = WEB_HTML.read_bytes()  # read per request: edit the page without restarting
            except OSError:
                self.send_error(500, 'web.html missing')
                return
            ctype = 'text/html; charset=utf-8'
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Leeg-Now', f'{time.time():.3f}')  # page measures WSL-vs-Windows clock skew
        try:  # page reloads itself when web.html changes (an open tab otherwise keeps the old code)
            self.send_header('X-Leeg-Page', str(int(WEB_HTML.stat().st_mtime)))
        except OSError:
            pass
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_a):
        pass


def matchup_record(history, your_champ, enemy):
    """(wins, losses) as your_champ vs this lane opponent, from the post-game history."""
    games = [h for h in history or [] if normalize(h.get('vs') or '') == normalize(enemy or '')
             and normalize(h.get('champ') or '') == normalize(your_champ or '')]
    return (sum(h.get('result') == 'Win' for h in games), sum(h.get('result') == 'Loss' for h in games))


def web_cs_state(session, champ_index, matchups, champ_folder, profile, build_pick, item_index,
                 matchup_db=None, runes=None, history=None):
    my_cell = session.get('localPlayerCellId', -1)
    my_pos, my_cid = '', 0
    for p in session.get('myTeam') or []:
        if p.get('cellId') == my_cell:
            my_pos = (p.get('assignedPosition') or '').lower()
            my_cid = p.get('championId') or p.get('championPickIntent') or 0
    me_name = champ_index.get(my_cid, '') if my_cid else ''
    enemies = []
    for p in session.get('theirTeam') or []:
        cid = p.get('championId') or 0
        if cid <= 0:
            continue
        name = champ_index.get(cid, f'#{cid}')
        pos = (p.get('assignedPosition') or '').lower()
        entry = (matchups or {}).get(normalize(name))
        lane = bool(my_pos and pos == my_pos)
        if _kit_db is not None:
            _kit_db.ensure_async(name)
        card = {'name': name, 'icon': champ_icon_url(name), 'pos': pos, 'lane': lane,
                'tier': entry[2] if entry else None,
                'note_personal': (entry[1] or '') if entry else '',
                'note_auto': (matchup_db.get_note(me_name, name) or '') if (matchup_db and me_name) else '',
                'kit': _kit_db.get_by_name(name) if _kit_db else None}
        if lane:
            card['record'] = matchup_record(history, me_name, name)
            card['rune_hints'] = rune_hints(runes or [], name, card['note_personal'])
        enemies.append(card)
    enemies.sort(key=lambda e: (not e['lane'], TIER_ORDER.get(e['tier'] or 'Tiny', 99)))
    build = None
    if build_pick:
        path = [n.strip() for n in build_path_summary(build_pick[1]).split('·') if n.strip()]
        build = {'name': _short_heading(build_pick[0]), 'items': _web_items(path, set(), item_index)}
    return {'mode': 'cs', 'phase': (session.get('timer') or {}).get('phase', ''), 'notes': champ_folder or '',
            'you': {'champ': me_name or '?', 'icon': champ_icon_url(me_name), 'splash': champ_splash_url(me_name), 'pos': my_pos},
            'comp': {'label': profile[0]} if profile and profile[3] else None,
            'build': build, 'enemies': enemies,
            'runes': [{'name': _short_heading(p['name']), 'full': p['name'], 'lines': p['lines'][:4]}
                      for p in (runes or [])]}


# ─── post-game review: per-game timeline -> data/games.jsonl ────────────────

GAMES_LOG = DATA_DIR / 'games.jsonl'
CS_TARGET = 7.0          # cs/min the page colors against (green at/above, amber within 1.5)
CS_MARKS = (10, 15, 20)  # minutes
LEGENDARY_MIN_COST = 2200


IDLE_GRACE_S = 30


NEXUS_END_WINDOW_S = 60


def infer_result(g):
    """Result when GameEnd never reached us (the API can close first): the side whose two nexus
    turrets both fell in the last NEXUS_END_WINDOW_S lost. Surrenders stay None."""
    team, late = g.get('team'), {}
    for owner, t in (g.get('nexus_kills') or {}).values():
        if g['time'] - t <= NEXUS_END_WINDOW_S:
            late[owner] = late.get(owner, 0) + 1
    down = [o for o, n in late.items() if n >= 2]
    if not team or len(down) != 1:
        return None
    return 'Loss' if down[0] == team else 'Win'


class GameTracker:
    """Records the player's timeline each in-game poll; `finish()` writes a summary
    when the game ends (Live API gone, or a new game starts). Games under 5 min
    (remakes) aren't saved."""

    def __init__(self):
        self.g = None
        self.last_seen = 0.0
        self.history = self._load()

    @staticmethod
    def _load(limit=20):
        try:
            lines = GAMES_LOG.read_text().splitlines()
        except OSError:
            return []
        out = []
        for ln in lines[-limit:]:
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
        return out

    def update(self, data, me, your_champ, game_time, item_index, champ_folder):
        if not me:
            return
        self.last_seen = time.time()
        if self.g and (game_time < self.g['time'] - 30 or your_champ != self.g['champ']):
            self.finish()
        if self.g is None:
            self.g = {'champ': your_champ, 'folder': champ_folder or '', 'icon': champ_icon_url(your_champ),
                      'started': time.strftime('%Y-%m-%d %H:%M'), 'time': game_time, 'cs_marks': {},
                      'items': [], 'deaths': [], 'seen': set(), 'result': None,
                      'scores': dict(me.get('scores') or {}), 'level': 0, 'joined': game_time,
                      'lane_marks': {}, 'death_info': {}, 'dead_s': 0, 'dead_since': None}
        g = self.g
        sc = me.get('scores') or {}
        # Started mid-game (leeg restarted): what's already owned/happened has no known time.
        late_start = g['joined'] > 90 and game_time == g['joined']
        prev_d = int((g['scores'] or {}).get('deaths', 0) or 0)
        d = int(sc.get('deaths', 0) or 0)
        if d > prev_d:
            g['deaths'].extend([game_time] * (d - prev_d))
        g['scores'], g['time'], g['level'] = dict(sc), game_time, me.get('level') or g['level']
        if not g.get('vs') and me.get('position'):
            g['vs'] = next((p.get('championName') for p in (data.get('allPlayers') or [])
                            if p.get('team') != me.get('team') and p.get('position') == me.get('position')), None)
        for m in CS_MARKS:
            if game_time >= m * 60 and str(m) not in g['cs_marks']:
                g['cs_marks'][str(m)] = int(sc.get('creepScore', 0) or 0)
                gap = lane_gap(data, me)
                if gap and m in (10, 15):
                    g['lane_marks'][str(m)] = {'cs': gap['cs'], 'lvl': gap['lvl']}
        # Time spent dead: summed from game-time while isDead (polls every ~3s).
        if me.get('isDead'):
            if g['dead_since'] is None:
                g['dead_since'] = game_time
        elif g['dead_since'] is not None:
            g['dead_s'] += max(0, game_time - g['dead_since'])
            g['dead_since'] = None
        # Each death: solo (lane opponent alone), gank (their jungler involved) or team fight.
        mine = {k for k in (me.get('riotIdGameName'), me.get('riotId'), me.get('summonerName')) if k}
        if mine:
            who = {}
            for pl in data.get('allPlayers') or []:
                for k in (pl.get('riotIdGameName'), pl.get('riotId'), pl.get('summonerName')):
                    if k:
                        who[k] = (pl.get('championName', '?'), pl.get('position') or '', pl.get('team'))
            for e in ((data.get('events') or {}).get('Events') or []):
                if e.get('EventName') != 'ChampionKill' or e.get('VictimName') not in mine:
                    continue
                eid = str(e.get('EventID', e.get('EventTime')))
                if eid in g['death_info']:
                    continue
                killer = who.get(e.get('KillerName'))
                helpers = [who[a] for a in (e.get('Assisters') or []) if a in who]
                if not killer:
                    kind = 'tower' if 'turret' in str(e.get('KillerName', '')).lower() else 'other'
                elif any(h[1] == 'JUNGLE' for h in [killer] + helpers):
                    kind = 'gank'
                elif not helpers and killer[1] == me.get('position'):
                    kind = 'solo'
                elif not helpers:
                    kind = 'roam'
                else:
                    kind = 'fight'
                g['death_info'][eid] = {'t': int(e.get('EventTime') or 0), 'by': killer[0] if killer else None,
                                        'help': [h[0] for h in helpers], 'kind': kind}
        for it in me.get('items') or []:
            iid = (it or {}).get('itemID')
            if not iid or iid in g['seen']:
                continue
            g['seen'].add(iid)
            info = (item_index or {}).get(iid) or {}
            name = info.get('name') or it.get('displayName', '')
            boots = normalize(name) in _BOOTS_NORMS
            if boots or (info.get('cost') or 0) >= LEGENDARY_MIN_COST:
                g['items'].append({'name': name, 'icon': info.get('icon', ''), 'boots': boots,
                                   't': None if late_start else game_time})
        g['team'] = me.get('team') or g.get('team')
        for e in ((data.get('events') or {}).get('Events') or []):
            if e.get('EventName') == 'GameEnd':
                g['result'] = 'Win' if str(e.get('Result', '')).lower().startswith('win') else 'Loss'
                g['game_end'] = True
            elif e.get('EventName') == 'TurretKilled':
                st = parse_structure(e.get('TurretKilled', ''))
                if st and st[2] == 'nexus':
                    g.setdefault('nexus_kills', {})[e.get('TurretKilled')] = (st[0], int(e.get('EventTime') or game_time))

    def end_if_gone(self, grace=None):
        """Idle poll: save the game once the live API has been gone for IDLE_GRACE_S.
        Returns True when a game was finished."""
        grace = IDLE_GRACE_S if grace is None else grace
        if self.g and time.time() - self.last_seen > grace:
            self.finish()
            return True
        return False

    def save_on_exit(self):
        """leeg stopping (--restart, Ctrl+C): save the game if it's over (GameEnd seen, or the
        API is already gone). A game still running is left to the next leeg, which picks it up
        as "started late"; saving it here too would log it twice."""
        if self.g and (self.g.get('result') or time.time() - self.last_seen > 5):
            self.finish()

    def finish(self):
        g, self.g = self.g, None
        if not g or g['time'] < 300:
            return None
        if not g['result']:
            g['result'] = infer_result(g)
        log.info('game end: GameEnd %s, result %s, last poll %d:%02d', 'seen' if g.get('game_end') else 'missed',
                 g['result'], g['time'] // 60, g['time'] % 60)
        sc = g['scores']
        minutes = g['time'] / 60
        bench = ((read_meta(g['folder']) or {}).get('benchmarks') or {}) if g['folder'] else {}
        summary = {
            'date': g['started'], 'champ': g['champ'], 'icon': g['icon'], 'result': g['result'],
            'vs': g.get('vs'), 'vs_icon': champ_icon_url(g.get('vs')) if g.get('vs') else '',
            'duration': g['time'], 'level': g['level'],
            'k': sc.get('kills', 0), 'd': sc.get('deaths', 0), 'a': sc.get('assists', 0),
            'cs': sc.get('creepScore', 0), 'cs_min': round((sc.get('creepScore', 0) or 0) / max(minutes, 1), 1),
            'cs_marks': g['cs_marks'], 'items': g['items'], 'deaths': g['deaths'],
            'item_bench': bench.get('item_minutes') or [],
            'lane_marks': g.get('lane_marks') or {},
            'death_info': sorted((g.get('death_info') or {}).values(), key=lambda d: d['t']),
            'dead_s': int(g.get('dead_s', 0) + (g['time'] - g['dead_since'] if g.get('dead_since') is not None else 0)),
            'ward_score': round(float(sc.get('wardScore', 0) or 0), 1),
            'joined': g['joined'] if g['joined'] > 90 else 0,
        }
        try:
            DATA_DIR.mkdir(exist_ok=True)
            with GAMES_LOG.open('a') as f:
                f.write(json.dumps(summary) + '\n')
        except OSError as e:
            log.error('games log: %s', e)
        self.history = (self.history + [summary])[-20:]
        log.info('game saved: %s %s %s/%s/%s %.1f cs/min', summary['result'], summary['champ'],
                 summary['k'], summary['d'], summary['a'], summary['cs_min'])
        return summary


def load_all_games():
    try:
        lines = GAMES_LOG.read_text().splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return out


def career_stats(games, target=CS_TARGET):
    """Everything-so-far numbers for the page's Stats tab. Fields recorded only by newer
    leeg versions (death_info, dead_s, lane_marks) count only the games that have them."""
    if not games:
        return None
    n = len(games)
    wins = sum(g.get('result') == 'Win' for g in games)
    losses = sum(g.get('result') == 'Loss' for g in games)
    streak, kind = 0, None
    for g in reversed(games):
        r = g.get('result')
        if r not in ('Win', 'Loss'):
            continue
        if kind is None:
            kind = r
        if r != kind:
            break
        streak += 1
    with_dead = [g for g in games if 'dead_s' in g]
    trend = []
    for g in games[-25:]:
        legs = sorted((i for i in g.get('items') or [] if not i.get('boots') and i.get('t') is not None),
                      key=lambda i: i['t'])
        bench = (g.get('item_bench') or [None])[0]
        trend.append({'date': g.get('date'), 'champ': g.get('champ'), 'vs': g.get('vs'), 'result': g.get('result'),
                      'cs_min': g.get('cs_min'), 'cs10': (g.get('cs_marks') or {}).get('10'),
                      'lane10': ((g.get('lane_marks') or {}).get('10') or {}).get('cs'),
                      'early_deaths': sum(1 for t in g.get('deaths') or [] if t < 900),
                      'first_item': legs[0]['t'] if legs else None,
                      'first_delta': (legs[0]['t'] - bench * 60) if legs and bench else None})
    # When you die: 2-minute buckets up to 40:00.
    buckets = [0] * 20
    for g in games:
        for t in g.get('deaths') or []:
            buckets[min(19, int(t // 120))] += 1
    nemesis, kinds = {}, {}
    for g in games:
        for d in g.get('death_info') or []:
            kinds[d.get('kind', 'other')] = kinds.get(d.get('kind', 'other'), 0) + 1
            if d.get('by'):
                e = nemesis.setdefault(d['by'], {'name': d['by'], 'icon': champ_icon_url(d['by']), 'kills': 0, 'ganks': 0})
                e['kills'] += 1
                e['ganks'] += d.get('kind') == 'gank'
    vs = {}
    for g in games:
        if not g.get('vs'):
            continue
        e = vs.setdefault(g['vs'], {'name': g['vs'], 'icon': g.get('vs_icon', ''), 'games': 0, 'w': 0, 'l': 0, 'lane': []})
        e['games'] += 1
        e['w'] += g.get('result') == 'Win'
        e['l'] += g.get('result') == 'Loss'
        lc = ((g.get('lane_marks') or {}).get('10') or {}).get('cs')
        if lc is not None:
            e['lane'].append(lc)
    for e in vs.values():
        e['lane'] = round(sum(e['lane']) / len(e['lane'])) if e['lane'] else None
    items = {}
    for g in games:
        for i in g.get('items') or []:
            if i.get('boots'):
                continue
            e = items.setdefault(i['name'], {'name': i['name'], 'icon': i.get('icon', ''), 'n': 0})
            e['n'] += 1
    comebacks = sum(1 for g in games if g.get('result') == 'Win'
                    and (((g.get('lane_marks') or {}).get('10') or {}).get('cs', 0) < 0
                         or ((g.get('cs_marks') or {}).get('10') or 999) < target * 10 - 10))
    best = max(games, key=lambda g: g.get('cs_min') or 0)
    return {
        'n': n, 'wins': wins, 'losses': losses, 'streak': {'n': streak, 'kind': kind},
        'played_s': sum(g.get('duration', 0) for g in games),
        'dead_s': sum(g.get('dead_s', 0) for g in with_dead), 'dead_games': len(with_dead),
        'avg_cs_min': round(sum(g.get('cs_min') or 0 for g in games) / n, 1),
        'trend': trend, 'death_buckets': buckets, 'death_kinds': kinds,
        'nemesis': sorted(nemesis.values(), key=lambda e: -e['kills'])[:6],
        'vs': sorted(vs.values(), key=lambda e: (-e['games'], e['name']))[:12],
        'items': sorted(items.values(), key=lambda e: -e['n'])[:8],
        'comebacks': comebacks,
        'best_cs': {'cs_min': best.get('cs_min'), 'date': best.get('date'), 'vs': best.get('vs')},
        'since': games[0].get('date'),
    }


GAMES_CSV_FIELDS = ('date', 'champ', 'vs', 'result', 'minutes', 'kills', 'deaths', 'assists', 'cs', 'cs_min',
                    'cs_at_10', 'cs_at_15', 'lane_cs_diff_10', 'lane_lvl_diff_10', 'lane_cs_diff_15',
                    'deaths_before_15', 'ganked', 'solo_deaths', 'time_dead_s', 'ward_score',
                    'first_item', 'first_item_min', 'first_item_vs_median_min', 'items')


def export_games_csv(path):
    """--export: one row per game from data/games.jsonl, for Excel / Sheets."""
    import csv
    games = load_all_games()
    with open(path, 'w', newline='') as f:
        w = csv.writer(f)
        w.writerow(GAMES_CSV_FIELDS)
        for g in games:
            lm = g.get('lane_marks') or {}
            legs = sorted((i for i in g.get('items') or [] if not i.get('boots') and i.get('t') is not None),
                          key=lambda i: i['t'])
            bench = (g.get('item_bench') or [None])[0]
            info = g.get('death_info') or []
            w.writerow([
                g.get('date'), g.get('champ'), g.get('vs') or '', g.get('result') or '',
                round((g.get('duration') or 0) / 60, 1), g.get('k'), g.get('d'), g.get('a'), g.get('cs'), g.get('cs_min'),
                (g.get('cs_marks') or {}).get('10', ''), (g.get('cs_marks') or {}).get('15', ''),
                (lm.get('10') or {}).get('cs', ''), (lm.get('10') or {}).get('lvl', ''), (lm.get('15') or {}).get('cs', ''),
                sum(1 for t in g.get('deaths') or [] if t < 900),
                sum(d.get('kind') == 'gank' for d in info) if info else '',
                sum(d.get('kind') == 'solo' for d in info) if info else '',
                g.get('dead_s', ''), g.get('ward_score', ''),
                legs[0]['name'] if legs else '', round(legs[0]['t'] / 60, 1) if legs else '',
                round(legs[0]['t'] / 60 - bench, 1) if legs and bench else '',
                ' | '.join(i['name'] for i in g.get('items') or []),
            ])
    return len(games)


def grade_game(g, target=CS_TARGET):
    """Post-game grade on how you played, not whether you won: CS/min 30, deaths before 15
    25, KDA 20, first item vs median 15, lane CS at 10 vs your laner 10 (unknown parts get
    half). S >= 85, A >= 72, B >= 58, C >= 44, else D. Returns {letter, score, parts, line}."""
    clamp = lambda v: max(0.0, min(1.0, v))
    parts = {}
    parts['cs'] = round(30 * clamp(((g.get('cs_min') or 0) - 4) / (target + 1 - 4)))
    early = sum(1 for t in g.get('deaths') or [] if t < 900)
    parts['deaths'] = (25, 18, 10)[early] if early < 3 else 0
    kda = ((g.get('k') or 0) + (g.get('a') or 0)) / max(1, g.get('d') or 0)
    parts['kda'] = round(20 * clamp(kda / 5))
    legs = sorted((i for i in g.get('items') or [] if not i.get('boots') and i.get('t') is not None), key=lambda i: i['t'])
    bench = (g.get('item_bench') or [None])[0]
    if legs and bench:
        delta = legs[0]['t'] - bench * 60
        parts['item'] = 15 if delta <= 0 else 10 if delta <= 60 else 5 if delta <= 120 else 0
    else:
        parts['item'] = 7
    lane = ((g.get('lane_marks') or {}).get('10') or {}).get('cs')
    parts['lane'] = 5 if lane is None else 10 if lane >= 10 else 7 if lane >= 0 else 4 if lane >= -15 else 0
    score = sum(parts.values())
    letter = 'S' if score >= 85 else 'A' if score >= 72 else 'B' if score >= 58 else 'C' if score >= 44 else 'D'
    csm, d = g.get('cs_min') or 0, g.get('d') or 0
    if letter == 'S':
        pool = [f'{csm} CS/min and {early} early deaths. Who are you and what did you do with Jay?',
                'Textbook. Frame this one.', 'The other team is writing a strongly worded letter.']
    elif early >= 3:
        pool = [f'{early} deaths before 15. The grey screen sends its regards.', 'Lane was a horror movie and you kept opening the door.']
    elif csm < target - 1.5:
        pool = [f'{csm} CS/min. The minions thank you for sparing them.', 'Farming is free gold. Free! Gold!']
    elif d == 0:
        pool = ['Zero deaths. Unkillable, like your champion said.', 'Not a single grey screen all game.']
    elif letter in ('A', 'B'):
        pool = ['Solid game. Clean it up and that is an S.', f'{csm} CS/min, decent lane, keep stacking these.']
    else:
        pool = ['A game was played. Next one.', 'We take the lessons and queue up.']
    line = pool[sum(map(ord, g.get('date') or '')) % len(pool)]
    return {'letter': letter, 'score': score, 'parts': parts, 'line': line}


MILESTONES = (  # id, title, how to get it
    ('first_win', 'First win logged', 'win a game with leeg running'),
    ('on_target', 'On target', f'finish a game at {CS_TARGET} CS/min or better'),
    ('farm8', 'Farm simulator', 'finish a game at 8+ CS/min'),
    ('clean15', 'Untouchable', 'no deaths before 15:00'),
    ('deathless', 'Immortal', 'a whole game without dying'),
    ('fast_item', 'Speed shopper', 'first item at or before the median'),
    ('comeback', 'Comeback kid', 'win after losing lane at 10'),
    ('revenge', 'Revenge', 'beat a lane opponent you lost to before'),
    ('big_game', 'Took over', '10+ kills in a game'),
    ('streak3', 'Heater', 'win 3 in a row'),
    ('grade_s', 'S rank', 'get an S grade'),
    ('ten_games', 'Regular', 'log 10 games'),
)


def milestones(games, target=CS_TARGET):
    """First time each MILESTONE was earned, walking the log in order."""
    got, lost_to, streak = {}, set(), 0
    for n, g in enumerate(games, 1):
        def earn(key):
            if key not in got:
                got[key] = {'date': g.get('date'), 'champ': g.get('champ'), 'vs': g.get('vs')}
        win = g.get('result') == 'Win'
        streak = streak + 1 if win else 0 if g.get('result') == 'Loss' else streak
        legs = sorted((i for i in g.get('items') or [] if not i.get('boots') and i.get('t') is not None), key=lambda i: i['t'])
        bench = (g.get('item_bench') or [None])[0]
        lane = ((g.get('lane_marks') or {}).get('10') or {}).get('cs')
        if win:
            earn('first_win')
        if (g.get('cs_min') or 0) >= target:
            earn('on_target')
        if (g.get('cs_min') or 0) >= 8:
            earn('farm8')
        if g.get('duration', 0) >= 900 and not any(t < 900 for t in g.get('deaths') or []):
            earn('clean15')
        if g.get('duration', 0) >= 900 and not g.get('d'):
            earn('deathless')
        if legs and bench and legs[0]['t'] <= bench * 60:
            earn('fast_item')
        if win and lane is not None and lane < 0:
            earn('comeback')
        if win and g.get('vs') in lost_to:
            earn('revenge')
        if g.get('result') == 'Loss' and g.get('vs'):
            lost_to.add(g['vs'])
        if (g.get('k') or 0) >= 10:
            earn('big_game')
        if streak >= 3:
            earn('streak3')
        if grade_game(g, target)['letter'] == 'S':
            earn('grade_s')
        if n >= 10:
            earn('ten_games')
    return [dict(id=k, title=t, how=h, **({'got': got[k]} if k in got else {})) for k, t, h in MILESTONES]


def rivalries(games, limit=4):
    """Champions you keep meeting: as your lane opponent (record) and as your killer."""
    r = {}
    for g in games:
        if g.get('vs'):
            e = r.setdefault(g['vs'], {'name': g['vs'], 'w': 0, 'l': 0, 'games': 0, 'kills': 0})
            e['games'] += 1
            e['w'] += g.get('result') == 'Win'
            e['l'] += g.get('result') == 'Loss'
        for d in g.get('death_info') or []:
            if d.get('by'):
                r.setdefault(d['by'], {'name': d['by'], 'w': 0, 'l': 0, 'games': 0, 'kills': 0})['kills'] += 1
    out = sorted(r.values(), key=lambda e: -(e['games'] * 3 + e['kills']))[:limit]
    for e in out:
        e['icon'], e['splash'] = champ_icon_url(e['name']), champ_splash_url(e['name'])
        e['status'] = ('revenge pending' if e['l'] > e['w'] else 'you own this lane' if e['w'] > e['l'] and e['w'] >= 2
                       else 'dead even' if e['games'] else 'keeps hunting you')
    return out


def macro_notes():
    """[{folder, name, md}] for each champion folder with a macro.md (the idle page's Macro tab)."""
    out = []
    for folder in [''] + available_champs():  # '' = the repo-root General page
        p = LEEG_ROOT / folder / 'macro.md'
        if p.exists():
            md = p.read_text(encoding='utf-8')
            title = md.splitlines()[0].lstrip('# ').split(' — ')[0].strip() if md else folder
            out.append({'folder': folder or 'general', 'name': title or folder, 'md': md})
    return out


def web_idle_state(tracker, client_open, all_games=None):
    hist = tracker.history if tracker else []
    return {'mode': 'idle', 'client': client_open, 'cs_target': CS_TARGET,
            'last': hist[-1] if hist else None,
            'history': [{'result': h.get('result'), 'cs_min': h.get('cs_min'), 'champ': h.get('champ'),
                         'icon': h.get('icon'), 'date': h.get('date'), 'vs': h.get('vs')} for h in hist[-10:]],
            'record': (dict(zip(('w', 'l'), matchup_record(hist, hist[-1].get('champ'), hist[-1].get('vs'))))
                       if hist and hist[-1].get('vs') else None),
            'stats': _with_fun(career_stats(games := (all_games if all_games is not None else load_all_games())), games),
            'grade': grade_game(hist[-1]) if hist else None,
            'macro': macro_notes(),
            'macro_default': champ_to_folder(hist[-1].get('champ'), available_champs()) if hist else None,
            'splash': champ_splash_url(hist[-1].get('champ')) if hist else ''}


def _with_fun(stats, games):
    if stats:
        stats['milestones'] = milestones(games)
        stats['rivals'] = rivalries(games)
    return stats


def open_page_when_needed(url, wait=3.5):
    """Open the page in the Windows browser unless a tab is already polling (restarting
    leeg shouldn't stack tabs). From WSL via cmd.exe start; elsewhere via webbrowser."""
    def run():
        time.sleep(wait)
        if time.time() - _web_last_poll >= wait:
            open_page(url)
    threading.Thread(target=run, daemon=True).start()


def open_page(url):
    try:
        if os.path.exists('/proc/sys/fs/binfmt_misc/WSLInterop'):
            subprocess.Popen(['cmd.exe', '/c', 'start', '', url], cwd='/mnt/c',
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            import webbrowser
            webbrowser.open(url)
    except OSError as e:
        log.error('open page: %s', e)


def start_web_server(port, host='127.0.0.1'):
    """Serve the page on <host>:<port> in a daemon thread. Returns the URL, or an error string.
    host is 0.0.0.0 only for --lan (the Windows portproxy forwards the LAN to WSL's address)."""
    try:
        srv = http.server.ThreadingHTTPServer((host, port), _WebHandler)
    except OSError as e:
        return None, f'web page off — port {port}: {e.strerror or e}'
    threading.Thread(target=srv.serve_forever, daemon=True, name='leeg-web').start()
    return f'http://localhost:{port}', None


_LAN_PS1_SRC = Path(__file__).with_name('lan_fix.ps1')
_LAN_PS1_WSL = '/mnt/c/Windows/Temp/leeg_lan_fix.ps1'
_LAN_PS1_WIN = r'C:\Windows\Temp\leeg_lan_fix.ps1'
_LAN_OUT_WSL = '/mnt/c/Windows/Temp/leeg_lan.txt'


def _lan_rule(port):
    """(listen address, connect address) of the current non-loopback portproxy rule for port, or None."""
    try:
        out = subprocess.run(['netsh.exe', 'interface', 'portproxy', 'show', 'v4tov4'], capture_output=True,
                             text=True, timeout=10, cwd='/mnt/c').stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for ln in out.splitlines():
        parts = ln.split()
        if len(parts) == 4 and parts[1] == str(port) and parts[0] not in ('127.0.0.1', '0.0.0.0'):
            return parts[0], parts[2]
    return None


def ensure_lan(port):
    """--lan: make the page reachable at http://<PC's LAN IP>:<port> from a phone/tablet.
    Re-runs lan_fix.ps1 elevated (one UAC prompt) only when the rule is missing or WSL's IP
    moved (it changes on reboot). Returns (url, None) or (None, reason)."""
    if not os.path.exists('/proc/sys/fs/binfmt_misc/WSLInterop'):
        return None, 'not WSL: open http://<this machine>:%d directly' % port
    try:
        wsl_ip = subprocess.run(['hostname', '-I'], capture_output=True, text=True, timeout=5).stdout.split()[0]
    except (OSError, subprocess.SubprocessError, IndexError):
        return None, "couldn't read WSL's IP"
    rule = _lan_rule(port)
    if not rule or rule[1] != wsl_ip:
        try:
            shutil.copyfile(_LAN_PS1_SRC, _LAN_PS1_WSL)
            subprocess.run(
                ['powershell.exe', '-NoProfile', '-Command',
                 f"Start-Process powershell.exe -Verb RunAs -Wait -WindowStyle Hidden "
                 f"-ArgumentList '-NoProfile -ExecutionPolicy Bypass -File {_LAN_PS1_WIN} -Port {port} -WslIp {wsl_ip}'"],
                capture_output=True, timeout=120, cwd='/mnt/c')
        except (OSError, subprocess.SubprocessError) as exc:
            return None, f'LAN setup failed: {type(exc).__name__}'
        rule = _lan_rule(port)
    if not rule or rule[1] != wsl_ip:
        return None, "LAN setup didn't take (UAC declined?) — see C:\\Windows\\Temp\\leeg_lan.log"
    return f'http://{rule[0]}:{port}', None


# ─── demo: preview the page without a game ──────────────────────────────────

DEMO_SEQUENCE = (('cs', 25), ('early', 40), ('mid', 45), ('dead', 25), ('review', 30))


def run_demo(mode, port, open_browser=True):
    """`--demo [cs|early|mid|dead|review]`: serve the page with a made-up Mundo vs fed
    crit Garen game. Real kits, icons and notes; fake scoreboard. No coach calls, no
    games.jsonl writes, no portproxy check. Cycles every view unless a mode is given."""
    print('leeg demo · loading champion + item data...', flush=True)
    champ_index, _ = fetch_champion_index()
    item_index = fetch_item_index()
    set_web_champ_index(champ_index)
    global _kit_db
    _kit_db = KitDB(patch=fetch_current_patch())
    cd = load_champ_data('mundo', {})
    mdb = MatchupDB(client=None)
    n2i = _build_name_to_id(item_index)
    item = lambda n: {'displayName': n, 'itemID': resolve_item_id(n, n2i)}

    roster = (  # name, position, early items, mid items, mid K/D/A, level
        ('Garen', 'TOP', ["Doran's Shield"], ['Infinity Edge', "Berserker's Greaves", 'Phantom Dancer', 'The Collector'], (9, 3, 1), 15),
        ('Lee Sin', 'JUNGLE', ['Gustwalker Hatchling'], ['Bastionbreaker', 'Voltaic Cyclosword', 'Plated Steelcaps'], (4, 4, 6), 13),
        ('Zoe', 'MIDDLE', ["Doran's Ring"], ["Luden's Echo", 'Stormsurge', "Sorcerer's Shoes"], (2, 5, 4), 13),
        ("Kog'Maw", 'BOTTOM', ["Doran's Ring"], ["Guinsoo's Rageblade", 'Navori Flickerblade', "Berserker's Greaves"], (1, 6, 2), 12),
        ('Teemo', 'UTILITY', ['World Atlas'], ["Zaz'Zak's Realmspike", 'Malignance'], (0, 6, 5), 11),
    )
    for name, *_ in roster:
        cid = _web_champ_ids.get(normalize(name))
        if cid:
            _kit_db.ensure(cid)

    lines = {'early': "Garen wants to Q-silence into his E spin, so start W the moment he presses Q and shove from level 2.",
             'mid': "Garen has Infinity Edge and Phantom Dancer now, so Randuin's goes next and you stop taking his side-lane duels."}
    coach = types.SimpleNamespace(lock=threading.Lock(), client=object(), error_msg='', last_bullets=[],
                                  last_response_at=0.0, last_live_build=[], last_diverged=False, last_change_reason='')
    set_web_coach(coach)

    seen_view = ['']

    def game(view, elapsed):
        mid = view != 'early'
        t = int((1500 if mid else 30) + elapsed)
        if view != seen_view[0]:   # each view starts like a fresh leeg: items owned now aren't "new"
            seen_view[0] = view
            _enemy_item_seen.clear()
            _enemy_item_clock[0] = 0
        enemies = []
        for name, pos, early_items, mid_items, kda, lvl in roster:
            k, d, a = kda if mid else (0, 0, 0)
            e = {'championName': name, 'position': pos, 'team': 'CHAOS', 'riotIdGameName': name,
                 'level': lvl if mid else 1, 'scores': {'kills': k, 'deaths': d, 'assists': a, 'creepScore': 150 if mid else 0},
                 'items': [item(n) for n in (mid_items if mid else early_items)]}
            if mid and name == 'Zoe':
                e.update(isDead=True, respawnTimer=max(0, 26 - int(elapsed)))
            if mid and name == 'Garen' and elapsed >= 4:   # finishes an item mid-view: the new-item flash
                e['items'].append(item('Mortal Reminder'))
            enemies.append(e)
        me = {'championName': 'Dr. Mundo', 'position': 'TOP', 'team': 'ORDER', 'riotIdGameName': 'you',
              'level': 14 if mid else 1, 'scores': {'kills': 3, 'deaths': 4, 'assists': 5, 'creepScore': 160} if mid
              else {'kills': 0, 'deaths': 0, 'assists': 0, 'creepScore': 0},
              'items': [item(n) for n in (['Heartsteel', "Warmog's Armor", 'Boots of Swiftness', 'Bramble Vest'] if mid else ["Doran's Shield"])]}
        if view == 'dead':
            me.update(isDead=True, respawnTimer=max(0, 30 - int(elapsed)))
        ev_list = [{'EventName': 'DragonKill', 'EventTime': et, 'DragonType': dt, 'KillerName': kn}
                   for et, dt, kn in ((420, 'Fire', 'Lee Sin'), (900, 'Water', 'you'), (1320, 'Air', 'Lee Sin')) if et < t]
        if mid:  # past laning: bot outer fell at 14:00; while dead, Lee Sin got the kill
            ev_list.append({'EventName': 'TurretKilled', 'EventTime': 840, 'KillerName': 'Jinx', 'TurretKilled': 'Turret_TChaos_L0_P3_511845594'})
        if view == 'mid' and elapsed >= 6:   # a triple kill a few seconds in: header glow + mascot cheer
            ev_list.append({'EventName': 'Multikill', 'EventTime': 1506, 'KillerName': 'you', 'KillStreak': 3})
        if view == 'dead':
            ev_list.append({'EventName': 'ChampionKill', 'EventTime': t - 4, 'KillerName': 'Lee Sin',
                            'VictimName': me.get('riotIdGameName', 'you'), 'Assisters': []})
        allies = [{'championName': n, 'position': p, 'team': 'ORDER', 'riotIdGameName': n, 'level': 14 if mid else 1,
                   'scores': {'kills': 4, 'deaths': 3, 'assists': 6, 'creepScore': 140} if mid else {},
                   'items': [item(i) for i in (its if mid else its[:1])]}
                  for n, p, its in (("Cho'Gath", 'JUNGLE', ['Heartsteel', "Mercury's Treads", 'Unending Despair']),
                                    ('Lissandra', 'MIDDLE', ["Luden's Echo", "Sorcerer's Shoes", "Zhonya's Hourglass"]),
                                    ('Jinx', 'BOTTOM', ['Infinity Edge', "Berserker's Greaves", "Runaan's Hurricane"]),
                                    ('Seraphine', 'UTILITY', ['Dream Maker', 'Moonstone Renewer', 'Ionian Boots of Lucidity']))]
        data = {'gameData': {'gameTime': t}, 'activePlayer': {'currentGold': 1650 if mid else 0},
                'allPlayers': [me] + allies + enemies, 'events': {'Events': ev_list}}
        with coach.lock:
            coach.last_bullets = [lines['mid' if mid else 'early']]
            coach.last_glance = "Back now, buy Warden's Mail for Randuin's." if mid else 'Start W when Garen presses Q.'
            coach.last_response_at = time.time() - 8
            coach.last_live_build = (['Heartsteel', "Warmog's Armor", 'Boots of Swiftness', "Randuin's Omen", 'Thornmail', 'Titanic Hydra']
                                     if mid else [])
            coach.last_diverged, coach.last_change_reason = mid, ("Randuin's for 9/3 crit Garen" if mid else '')
        ev = parse_events(data)
        prof = compute_damage_profile(enemies, item_index)
        pick = pick_build_variant(cd['build_variants'], prof[0], ap_count=prof[1], ad_count=prof[2])
        return web_game_state(data, 'Dr. Mundo', me, enemies, ev, objective_timers(t, ev), t, False, prof, pick,
                              coach, item_index, coach.last_live_build or None, 'mundo', cd['matchups'], mdb,
                              cd.get('win_conditions', ''))

    def champ_select():
        ids = {n: _web_champ_ids.get(normalize(n)) for n, *_ in roster}
        sess = {'localPlayerCellId': 1, 'timer': {'phase': 'BAN_PICK'},
                'myTeam': [{'cellId': 1, 'championId': _web_champ_ids.get('drmundo'), 'assignedPosition': 'top'}],
                'theirTeam': [{'championId': ids[n], 'assignedPosition': pos.lower()} for n, pos, *_ in roster]}
        hist = [{'champ': 'Dr. Mundo', 'vs': 'Garen', 'result': r} for r in ('Win', 'Loss', 'Win')]
        return web_cs_state(sess, champ_index, cd['matchups'], 'mundo', None,
                            pick_build_variant(cd['build_variants'], 'Standard'), item_index, mdb, cd.get('runes'), hist)

    def review():
        icon = lambda n: (item_index.get(resolve_item_id(n, n2i)) or {}).get('icon', '')
        last = {'date': time.strftime('%Y-%m-%d %H:%M'), 'champ': 'Dr. Mundo', 'icon': champ_icon_url('Dr. Mundo'),
                'result': 'Win', 'vs': 'Garen', 'vs_icon': champ_icon_url('Garen'), 'duration': 1949, 'level': 18,
                'k': 4, 'd': 3, 'a': 6, 'cs': 204, 'cs_min': 6.3, 'cs_marks': {'10': 56, '15': 89, '20': 121},
                'items': [{'name': n, 'icon': icon(n), 't': tt, 'boots': b} for n, tt, b in
                          (("Warmog's Armor", 888, False), ('Boots of Swiftness', 1011, True), ('Heartsteel', 1290, False),
                           ("Dead Man's Plate", 1641, False))],
                'deaths': [207, 669, 1182], 'item_bench': ((read_meta('mundo') or {}).get('benchmarks') or {}).get('item_minutes', []),
                'joined': 0, 'lane_marks': {'10': {'cs': -14, 'lvl': -1}, '15': {'cs': -6, 'lvl': 0}},
                'death_info': [{'t': 207, 'by': 'Lee Sin', 'help': ['Garen'], 'kind': 'gank'},
                               {'t': 669, 'by': 'Garen', 'help': [], 'kind': 'solo'},
                               {'t': 1182, 'by': 'Zoe', 'help': ['Lee Sin', "Kog'Maw"], 'kind': 'fight'}],
                'dead_s': 96, 'ward_score': 14.2}
        # 18 made-up past games so the Stats tab has something to show (seeded: same every run).
        import random
        rnd = random.Random(7)
        foes = ['Garen', 'Darius', 'Jax', 'Teemo', 'Sett', 'Garen', 'Fiora', 'Darius', 'Garen']
        killers = ['Lee Sin', 'Garen', 'Darius', 'Kayn', 'Viego', 'Zed', 'Jax']
        past = []
        for i in range(17):
            vs = foes[i % len(foes)]
            dur = rnd.randint(1450, 2300)
            deaths = sorted(rnd.choice([rnd.randint(150, 260), rnd.randint(400, 1300), rnd.randint(1300, dur)])
                            for _ in range(rnd.randint(2, 7)))
            info = [{'t': t, 'by': rnd.choice(killers), 'help': [], 'kind': rnd.choice(['gank', 'gank', 'solo', 'fight', 'roam'])}
                    for t in deaths]
            csm = round(rnd.uniform(4.6, 7.3) + i * 0.05, 1)
            first = rnd.randint(780, 1080)
            past.append(dict(last, date=f'2026-10-{i + 10:02d} 20:{i * 3 % 60:02d}', vs=vs, vs_icon=champ_icon_url(vs),
                             result=rnd.choice(['Win', 'Loss', 'Win']), duration=dur, cs_min=csm,
                             cs=int(csm * dur / 60), d=len(deaths), deaths=deaths, death_info=info,
                             cs_marks={'10': int(csm * 10 - rnd.randint(0, 12))},
                             lane_marks={'10': {'cs': rnd.randint(-25, 15), 'lvl': rnd.choice([-1, 0, 0, 1])}},
                             dead_s=sum(rnd.randint(14, 45) for _ in deaths),
                             items=[dict(it, t=first + n * rnd.randint(300, 420)) for n, it in enumerate(last['items'])]))
        hist = (past + [last])[-20:]
        return web_idle_state(types.SimpleNamespace(history=hist), True, past + [last])

    build = {'cs': lambda el: champ_select(), 'review': lambda el: review()}
    url = err = None
    for p in (port, port + 1, port + 2):
        url, err = start_web_server(p)
        if url:
            break
    if not url:
        print(f'  {err}', file=sys.stderr)
        return
    if open_browser:
        open_page_when_needed(url)
    seq = [(mode, None)] if mode and mode != 'all' else list(DEMO_SEQUENCE)
    print(f'leeg demo · open {url}  ({"cycling " + " → ".join(m for m, _ in seq) if len(seq) > 1 else mode} · Ctrl+C to stop)', flush=True)
    while True:
        for view, dur in seq:
            start = time.time()
            while dur is None or time.time() - start < dur:
                el = time.time() - start
                st = build[view](el) if view in build else game(view, el)
                st['demo'] = {'view': view, 'left': None if dur is None else int(dur - el)}
                set_web_state(st)
                time.sleep(1)


def page_is_up(url):
    try:
        with urllib.request.urlopen(url + '/state', timeout=1.5) as r:
            return r.status == 200
    except (OSError, ValueError):
        return False


def stop_running_instance(pid_str):
    """SIGTERM the leeg holding the lock (only if its cmdline is live.py), wait for the lock."""
    try:
        pid = int(pid_str)
        cmd = Path(f'/proc/{pid}/cmdline').read_bytes().replace(b'\0', b' ').decode(errors='replace')
    except (ValueError, OSError):
        print(f'Could not find the running leeg (pid {pid_str}).', file=sys.stderr)
        return False
    if 'live.py' not in cmd:
        print(f'pid {pid} is not leeg ({cmd.strip()[:60]}) — not stopping it.', file=sys.stderr)
        return False
    print(f'leeg live · stopping the running leeg (pid {pid})...', flush=True)
    import signal
    os.kill(pid, signal.SIGTERM)
    for _ in range(50):
        try:
            if Path(f'/proc/{pid}/stat').read_text().split(')', 1)[1].split()[0] == 'Z':
                return True  # exited, not yet reaped
        except (OSError, IndexError):
            return True
        time.sleep(0.1)
    print(f'pid {pid} did not stop — close its window and run leeg again.', file=sys.stderr)
    return False


def acquire_instance_lock():
    """flock a pidfile so only one live loop runs. A forgotten second instance
    double-fires every coach trigger and runs stale build.md / code (it ran for
    3 days once, recommending Mercury's off an old swap rule). Returns the open
    file (keep it referenced) or the other instance's pid string."""
    DATA_DIR.mkdir(exist_ok=True)
    f = open(_INSTANCE_LOCK, 'a+')
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.seek(0)
        return f.read().strip() or '?'
    f.seek(0); f.truncate(); f.write(str(os.getpid())); f.flush()
    return f


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--champ', default=None, help='force a specific champion folder (default: auto-detect)')
    ap.add_argument('--host', default=None, help='override Live Client / LCU host (default: auto-detect)')
    ap.add_argument('--lockfile', default=None, help='path to League lockfile (default: auto-detect under /mnt)')
    ap.add_argument('--max-chars', type=int, default=600, help='max chars per matchup body')
    ap.add_argument('--poll', type=float, default=POLL_SECONDS, help='poll interval in seconds')
    ap.add_argument('--add-champ', dest='add_champ', metavar='NAME',
                    help='create a new champion folder with template files and exit')
    ap.add_argument('--source', dest='source', metavar='URL',
                    help='source guide URL (used with --add-champ; saved to meta.json)')
    ap.add_argument('--web-port', type=int, default=WEB_PORT, help=f'local page port (default {WEB_PORT})')
    ap.add_argument('--no-web', action='store_true', default=False, help='do not serve the local page')
    ap.add_argument('--no-open', action='store_true', default=False,
                    help="don't open the page in the browser (it only opens when no tab is already showing it)")
    ap.add_argument('--demo', nargs='?', const='all', choices=['all', 'cs', 'early', 'mid', 'dead', 'review'],
                    help='preview the page with a made-up game (no League needed); cycles every view, or pick one')
    ap.add_argument('--tts', action='store_true', default=False,
                    help='speak coach lines (off by default; the page and terminal show them)')
    ap.add_argument('--no-tts', action='store_true', default=False, help=argparse.SUPPRESS)  # old default-on flag
    ap.add_argument('--lan', action='store_true', default=False,
                    help='also serve the page to your home network, for a phone or tablet (one admin prompt the first time)')
    ap.add_argument('--restart', action='store_true', default=False,
                    help='stop an already-running leeg and start this one')
    ap.add_argument('--show-matchups', dest='show_matchups', metavar='CHAMP',
                    help='print all cached matchup pair notes for a player champion and exit')
    ap.add_argument('--export', nargs='?', const=str(DATA_DIR / 'games.csv'), metavar='PATH',
                    help='write every logged game to a CSV (default data/games.csv) for Excel / Sheets, and exit')
    ap.add_argument('--build-notes', dest='build_notes', nargs='*', metavar='CHAMP',
                    help='generate all missing champion notes and matchup pairs now (optionally only for these champion folders) and exit')
    ap.add_argument('--sync-champ-constants', dest='sync_champ_constants', action='store_true',
                    help='print a patch-sync diff of champs missing from CHAMP_DAMAGE / CHAMP_THREAT_TAGS and exit')
    args = ap.parse_args()

    if args.add_champ:
        scaffold_champ(args.add_champ, args.source, fetch_current_patch())
        return

    if args.show_matchups:
        show_matchup_notes(args.show_matchups)
        return

    if args.export:
        n = export_games_csv(args.export)
        print(f'leeg · wrote {n} game(s) to {args.export}')
        win = subprocess.run(['wslpath', '-w', args.export], capture_output=True, text=True).stdout.strip() \
            if os.path.exists('/proc/sys/fs/binfmt_misc/WSLInterop') else ''
        if win:
            print(f'       open it in Excel from Windows: {win}')
        return

    if args.build_notes is not None:
        build_notes(args.build_notes)
        return

    if args.sync_champ_constants:
        sync_champ_constants()
        return

    if args.demo:
        try:
            run_demo(args.demo, args.web_port, not args.no_open)
        except KeyboardInterrupt:
            print()
        return

    instance_lock = acquire_instance_lock()
    if isinstance(instance_lock, str) and args.restart:
        if stop_running_instance(instance_lock):
            instance_lock = acquire_instance_lock()
    if isinstance(instance_lock, str):
        # One live loop only (two double-fire every coach trigger). `leeg` typed again
        # means "show me the app": open the running one's page if it has one.
        url = f'http://localhost:{args.web_port}'
        if page_is_up(url):
            print(f'leeg is already running (pid {instance_lock}) — opening the page: {url}')
            if not args.no_open:
                open_page(url)
        else:
            print(f'leeg is already running (pid {instance_lock}) with no page at {url} (older code or --no-web). '
                  f'Run `leeg --restart` to stop it and start this one, or close that window first.',
                  file=sys.stderr)
        return

    available = available_champs()
    if not available:
        print(f'No champ folders with build.md or matchups.md found under {LEEG_ROOT}', file=sys.stderr)
        sys.exit(1)

    override = args.champ
    if override:
        folder = LEEG_ROOT / override
        if not folder.is_dir() or not any((folder / f).exists() for f in ('matchups.md', 'build.md')):
            print(f'Cannot find {LEEG_ROOT / override} (need at least a build.md)', file=sys.stderr)
            sys.exit(1)

    champ_cache = {}
    if override:
        load_champ_data(override, champ_cache)

    hosts = candidate_hosts(args.host)
    if not args.host:
        print('leeg live · checking WSL portproxy...', flush=True)
        pp_status = ensure_portproxy(windows_host_ip())
        if pp_status:
            print(f'  {pp_status}', flush=True)
    print(f'leeg live · loading champion + item indices...', flush=True)
    champ_index, champ_aliases = fetch_champion_index()
    if not champ_index:
        print('  warning: could not fetch champion index from CommunityDragon', file=sys.stderr)
    else:
        # Audit: champs the Live API may surface (by alias) that we don't classify.
        # Falls back to Mixed for anything missing — safe but loses build-picker fidelity.
        unclassified = sorted(
            normalize(a) for a in champ_aliases
            if normalize(a) and normalize(a) not in CHAMP_DAMAGE
        )
        if unclassified:
            print(f'  note: {len(unclassified)} champ(s) missing from CHAMP_DAMAGE — '
                  f'will default to Mixed: {", ".join(unclassified)}', flush=True)
        # Untagged-by-threat audit: champs CHAMP_DAMAGE classifies but
        # CHAMP_THREAT_TAGS doesn't. Untagged → no TEAM THREATS contribution
        # (safe failure mode). Lists champs worth considering for tagging.
        untagged = sorted(c for c in CHAMP_DAMAGE if c not in CHAMP_THREAT_TAGS)
        if untagged:
            print(f'  note: {len(untagged)} champ(s) have no TEAM THREATS tag '
                  f'(no comp-aware contribution): {", ".join(untagged)}', flush=True)
        # Alias-form gap audit: for champs whose Live API alias differs from
        # their display-name form, both must coexist in classification dicts.
        # Otherwise comp signals silently drop when the API surfaces the
        # other form (e.g. wukong tagged but monkeyking missing).
        alias_gaps = []
        for a, b in ALIAS_PAIRS:
            for label, src in (('CHAMP_DAMAGE', CHAMP_DAMAGE),
                               ('CHAMP_THREAT_TAGS', CHAMP_THREAT_TAGS)):
                in_a, in_b = (a in src), (b in src)
                if in_a != in_b:
                    present, missing = (a, b) if in_a else (b, a)
                    alias_gaps.append(f'{missing} (paired with {present}, only in {label})')
        if alias_gaps:
            print(f'  note: {len(alias_gaps)} alias-form gap(s) — '
                  f'{"; ".join(alias_gaps)}', flush=True)
    item_index = fetch_item_index()
    if not item_index:
        print('  warning: could not fetch item index — falling back to archetype-only', file=sys.stderr)
    set_removed_items(item_index)
    set_web_champ_index(champ_index)
    if not args.no_web:
        web_url, web_err = start_web_server(args.web_port, '0.0.0.0' if args.lan else '127.0.0.1')
        print(f'leeg live · page: {web_url} (open on the second monitor)' if web_url else f'  {web_err}', flush=True)
        if web_url and args.lan:
            lan_url, lan_err = ensure_lan(args.web_port)
            print(f'leeg live · on your phone/tablet (same Wi-Fi): {lan_url}' if lan_url else f'  {lan_err}', flush=True)
        if web_url and not args.no_open:
            open_page_when_needed(web_url)

    current_patch = fetch_current_patch()
    print(f'leeg live · current patch: {current_patch or "unknown"}', flush=True)
    if current_patch:
        for folder in available:
            meta = read_meta(folder)
            if not meta:
                print(f'  drift: {folder} — no meta.json (run with --add-champ to scaffold or backfill manually)')
                continue
            drift = patch_drift(meta.get('patch_reviewed'), current_patch)
            if drift:
                print(f'  drift: {folder} — {drift}')

    lockfile = find_lockfile(args.lockfile)
    mode_label = f'override --champ {override}' if override else f'auto-detect ({len(available)} profiles)'
    print(f'leeg live · live API hosts={hosts}  lockfile={lockfile}  notes={mode_label}', flush=True)

    log.info('=== leeg started ===')
    import signal
    def _stopped(signum, frame):  # `leeg --restart` from another window
        print('\nleeg live · stopped: a newer leeg took over (leeg --restart).', flush=True)
        log.info('stopped by SIGTERM')
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, _stopped)
    coach = Coach()
    coach.tts = args.tts and not args.no_tts
    if coach.tts:
        warmup_tts()
    if coach.enabled:
        tts_label = f' · tts={_tts_mode()}' if coach.tts else ' · tts=off'
        print(f'leeg live · coach: enabled (model={coach.model}, cooldown={coach.cooldown_seconds}s{tts_label})', flush=True)
    else:
        print(f'leeg live · coach: disabled — {coach.error_msg}', flush=True)

    global _kit_db
    _kit_db = KitDB(patch=current_patch)
    champ_db = ChampDB(
        client=coach.client if coach.enabled else None,
        patch=current_patch,
        kit_db=_kit_db,
    )
    db_count = len(champ_db._notes)
    print(f'leeg live · champ db: {db_count} champion note(s) cached', flush=True)
    matchup_db = MatchupDB(
        client=coach.client if coach.enabled else None,
        patch=current_patch,
        kit_db=_kit_db,
    )
    matchup_db.context = matchup_context(available, champ_index)
    pair_count = len(matchup_db._notes)
    print(f'leeg live · matchup db: {pair_count} pair note(s) cached', flush=True)

    tracker = GameTracker()
    set_web_coach(coach)
    try:
        _main_loop(args, hosts, lockfile, available, override, champ_index, champ_cache, item_index,
                   coach, champ_db, matchup_db, tracker)
    finally:
        tracker.save_on_exit()


def _main_loop(args, hosts, lockfile, available, override, champ_index, champ_cache, item_index,
               coach, champ_db, matchup_db, tracker):
    last_sig = None
    last_state = None
    last_champ = None  # last successfully resolved champ folder, used as fallback
    while True:
        # Mode 1: in-game
        data, host = fetch_game(hosts)
        if data:
            your_champ_api, enemies, me_game = find_active_team(data)
            if override:
                champ_folder = override
            else:
                champ_folder = champ_to_folder(your_champ_api, available) or last_champ
            if not champ_folder and your_champ_api:
                champ_folder = f'{CLASS_DEFAULT_PREFIX}{_player_class(your_champ_api)}'
            cdata = load_champ_data(champ_folder, champ_cache) if champ_folder else {'matchups': {}, 'build_variants': []}
            if champ_folder:
                last_champ = champ_folder
            tracker.update(data, me_game, your_champ_api, int((data.get('gameData') or {}).get('gameTime', 0)),
                           item_index, champ_folder)

            profile = compute_damage_profile(enemies, item_index)
            my_pos = (me_game.get('position') or '').upper() if me_game else ''
            laner = next((e for e in enemies if my_pos and (e.get('position') or '').upper() == my_pos), None)
            laner_entry = cdata['matchups'].get(normalize(laner.get('championName', ''))) if laner else None
            laner_tag = laner_build_tag(laner_entry)
            _threats = compute_team_threats(enemies, item_index)
            has_healer = bool(_threats.get('tags', {}).get('HEALING'))
            no_warmogs = warmogs_blocked(enemies)
            build_pick = pick_build_variant(cdata['build_variants'], profile[0], preferred_tag=laner_tag, ap_count=profile[1], ad_count=profile[2], has_healer=has_healer, no_warmogs=no_warmogs, ap_assassin=has_ap_assassin(enemies, item_index), tank_count=count_tanks(enemies, item_index)) if cdata['build_variants'] else None

            sig = json.dumps({
                'mode': 'game',
                'champ': champ_folder,
                'profile': profile[0],
                't': int((data.get('gameData') or {}).get('gameTime', 0)),
                'players': [
                    (p.get('championName'), p.get('level'),
                     tuple((i or {}).get('itemID') for i in (p.get('items') or [])))
                    for p in (data.get('allPlayers') or [])
                ],
            }, sort_keys=True)
            if sig != last_sig:
                sys.stdout.write(render_in_game(data, cdata['matchups'], host, args.max_chars, champ_folder, profile, build_pick, coach, item_index, champ_db, swaps=cdata.get('swaps') or [], win_condition=cdata.get('win_conditions') or '', side_selection=cdata.get('side_selection') or '', matchup_db=matchup_db, item_pool=cdata.get('item_pool'), build_variants=cdata.get('build_variants')))
                sys.stdout.flush()
                last_sig, last_state = sig, 'game'
            time.sleep(args.poll)
            continue

        # Mode 2: champ select
        cs = None
        if lockfile and lockfile.exists():
            lockinfo = parse_lockfile(lockfile)
            if lockinfo:
                cs = fetch_champ_select(lockinfo, hosts)
        if cs:
            if tracker.g:
                tracker.finish()
            my_cell = cs.get('localPlayerCellId', -1)
            my_champ_id = 0
            for p in (cs.get('myTeam') or []):
                if p.get('cellId') == my_cell:
                    my_champ_id = p.get('championId') or p.get('championPickIntent') or 0
                    break
            my_champ_name = champ_index.get(my_champ_id, '') if my_champ_id else ''
            if override:
                champ_folder = override
            else:
                champ_folder = champ_to_folder(my_champ_name, available) or last_champ
            cdata = load_champ_data(champ_folder, champ_cache) if champ_folder else {'matchups': {}, 'build_variants': []}
            if champ_folder:
                last_champ = champ_folder

            their_team = cs.get('theirTeam') or []
            cs_enemies = [{'championName': champ_index.get(p.get('championId') or 0, '')} for p in their_team if (p.get('championId') or 0) > 0]
            profile = compute_damage_profile(cs_enemies)  # no items in champ select
            _cs_threats = compute_team_threats(cs_enemies)  # no items; healer detection by archetype only
            cs_has_healer = bool(_cs_threats.get('tags', {}).get('HEALING'))
            cs_no_warmogs = warmogs_blocked(cs_enemies)  # no items in champ select: names only
            build_pick = pick_build_variant(cdata['build_variants'], profile[0], ap_count=profile[1], ad_count=profile[2], has_healer=cs_has_healer, no_warmogs=cs_no_warmogs, ap_assassin=has_ap_assassin(cs_enemies, item_index), tank_count=count_tanks(cs_enemies, item_index)) if cdata['build_variants'] and cs_enemies else None

            sig = json.dumps({
                'mode': 'cs',
                'champ': champ_folder,
                'profile': profile[0],
                'n_enemies': len(cs_enemies),
                'phase': (cs.get('timer') or {}).get('phase'),
                'bans': cs.get('bans'),
                'myTeam': [(p.get('cellId'), p.get('championId'), p.get('championPickIntent'), p.get('assignedPosition')) for p in (cs.get('myTeam') or [])],
                'theirTeam': [(p.get('championId'), p.get('assignedPosition')) for p in (cs.get('theirTeam') or [])],
            }, sort_keys=True)
            if sig != last_sig:
                sys.stdout.write(render_champ_select(cs, champ_index, cdata['matchups'], args.max_chars, champ_folder, profile, build_pick))
                sys.stdout.flush()
                last_sig, last_state = sig, 'cs'
            # Every poll, not just on change: kits land a moment after a pick shows up.
            try:
                set_web_state(web_cs_state(cs, champ_index, cdata['matchups'], champ_folder, profile, build_pick,
                                           item_index, matchup_db, cdata.get('runes'), tracker.history))
            except Exception as e:
                log.error('web state: %s: %s', type(e).__name__, e)
            time.sleep(args.poll)
            continue

        # Mode 3: idle. The live API drops out for a poll or two mid-game (loading
        # spikes, Vanguard, reconnects); only call the game over after 30s without it,
        # or one hiccup splits a game into a no-result record plus a "started late" one.
        if tracker.end_if_gone():
            last_state = None  # re-render idle with the new review
        if last_state != 'idle':
            try:
                lf_size = lockfile.stat().st_size if lockfile and lockfile.exists() else 0
            except OSError:
                lf_size = 0
            sys.stdout.write(render_idle(hosts, lockfile, lf_size, available, override,
                                         last=tracker.history[-1] if tracker.history else None))
            sys.stdout.flush()
            set_web_state(web_idle_state(tracker, bool(lf_size)))
            last_state = 'idle'
            last_sig = None
        time.sleep(args.poll)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print()
