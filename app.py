import os
import sys
import json
import struct
import time
import threading
import logging
from collections import deque
from urllib.parse import urlparse
import requests
import https_client
from flask import Flask, jsonify, request, render_template
from item_names import GEN2_ITEM_NAMES, GEN3_ITEM_NAMES, GEN4_ITEM_NAMES

log = logging.getLogger("hexdex.app")
scan_log = logging.getLogger("hexdex.scan")
net_log = logging.getLogger("hexdex.network")
file_log = logging.getLogger("hexdex.files")

# ---------------------------------------------------------------------------
# Path setup — works both when run normally and when frozen by PyInstaller
# ---------------------------------------------------------------------------
DATA_FOLDER_NAME = "HexDex-data"


def app_folder(executable, frozen, source_dir, platform=sys.platform):
    """Return the folder the user sees the app in, so data can live beside it.

    From source: the project folder. Packaged: the executable's folder, except on
    macOS, where the executable is inside HexDex.app/Contents/MacOS/ and the
    folder that holds HexDex.app is returned instead.
    """
    if not frozen:
        return source_dir
    folder = os.path.dirname(os.path.abspath(executable))
    if platform == "darwin":
        probe = folder
        while os.path.dirname(probe) != probe:
            if probe.lower().endswith(".app"):
                return os.path.dirname(probe)
            probe = os.path.dirname(probe)
    return folder


def copy_legacy_data(legacy_dir, data_dir):
    """Copy data from the old cache/ folder into the new data folder, once.

    Runs only when the new folder does not exist yet. The old folder is left as it
    is, so nothing of the user's is moved or deleted. Returns True if it copied.
    """
    if os.path.exists(data_dir) or not os.path.isdir(legacy_dir):
        return False
    import shutil
    shutil.copytree(legacy_dir, data_dir)
    return True


if getattr(sys, 'frozen', False):
    # Running as a PyInstaller build
    template_folder = os.path.join(sys._MEIPASS, 'templates')
    app = Flask(__name__, template_folder=template_folder)
    LEGACY_CACHE_DIR = os.path.join(os.path.dirname(sys.executable), "cache")
else:
    # Running normally via python app.py or python launch.py
    app = Flask(__name__)
    LEGACY_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache")

BASE_DIR = app_folder(sys.executable, getattr(sys, 'frozen', False),
                      os.path.dirname(os.path.abspath(__file__)))

POKEAPI_BASE  = "https://pokeapi.co/api/v2"
CACHE_DIR     = os.path.join(BASE_DIR, DATA_FOLDER_NAME)  # all user data, settings and downloads
CACHE_FILE    = os.path.join(CACHE_DIR, "pokeapi_cache.json")
IMAGE_DIR     = os.path.join(CACHE_DIR, "images")
NOTES_FILE    = os.path.join(CACHE_DIR, "notes.json")

# Logging starts after this (in launch.py), so it reads LEGACY_COPIED and reports the copy then.
LEGACY_COPIED = copy_legacy_data(LEGACY_CACHE_DIR, CACHE_DIR)
os.makedirs(IMAGE_DIR, exist_ok=True)

# Read-only progress polling runs alongside one scan; cache writes stay sequential.
SCAN_LOCK = threading.Lock()
PROGRESS_LOCK = threading.Lock()
SCAN_CONTEXT = threading.local()
SCAN_PROGRESS = {"scan_id": None, "running": False, "completed": 0, "total": 0,
                 "started": None, "finished": None, "message": "", "request_started": None}
SCAN_LOG = deque(maxlen=12)


def scan_progress(message=None, **updates):
    if not getattr(SCAN_CONTEXT, "active", False):
        return
    with PROGRESS_LOCK:
        SCAN_PROGRESS.update(updates)
        if message is not None:
            SCAN_PROGRESS["message"] = message
            SCAN_LOG.append(f'{time.strftime("%H:%M:%S")}  {message}')


def fetch_with_progress(url, **kwargs):
    """Report the existing bounded request without changing scan ordering."""
    path = urlparse(url).path
    label = path.split('/api/v2/')[-1].strip('/') if '/api/v2/' in path else f'artwork {os.path.basename(path)}'
    host = urlparse(url).netloc
    started = time.monotonic()
    scan_progress(f'Fetching {label}', request_started=started)
    try:
        response = https_client.get(url, **kwargs)
        response.raise_for_status()
    except requests.RequestException as error:
        status = getattr(getattr(error, 'response', None), 'status_code', None)
        bad_certificate = https_client.is_certificate_error(error)
        net_log.warning('GET %s %s failed after %.1f s: %s', host, path, time.monotonic() - started,
                        f'certificate refused ({error})' if bad_certificate else status or type(error).__name__)
        reason = f'{https_client.CERTIFICATE_MESSAGE} Continuing' if bad_certificate else f'{type(error).__name__}; continuing'
        scan_progress(f'{label}: {reason} without this download', request_started=None)
        raise
    elapsed = time.monotonic() - started
    net_log.info('GET %s %s %s in %.1f s', host, path, response.status_code, elapsed)
    if elapsed > 5:
        net_log.warning('Slow request: %s %s took %.1f s', host, path, elapsed)
    scan_progress(f'Received {label} ({elapsed:.1f}s)', request_started=None)
    return response


def load_build_version():
    """Read release metadata bundled by Actions, without labelling local runs as releases."""
    if not getattr(sys, 'frozen', False):
        return "Development build"
    metadata_path = os.path.join(sys._MEIPASS, "build-version.json")
    try:
        with open(metadata_path, encoding="utf-8") as metadata_file:
            version = json.load(metadata_file).get("version")
        if isinstance(version, str) and version.strip():
            return f"v{version}"
    except (OSError, ValueError, AttributeError):
        pass
    return "Unknown build"

# ---------------------------------------------------------------------------
# Notes and tags (keyed by filename - one record per variant file)
# ---------------------------------------------------------------------------

def load_notes():
    if os.path.exists(NOTES_FILE):
        try:
            with open(NOTES_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, ValueError) as e:
            file_log.warning("notes.json can't be read (%s). Starting with empty notes.", e)
            return {}
    return {}

def save_notes(notes):
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(NOTES_FILE, "w", encoding="utf-8") as f:
        json.dump(notes, f, indent=2)

# ---------------------------------------------------------------------------
# PokéAPI cache layer
# ---------------------------------------------------------------------------

def load_cache():
    if os.path.exists(CACHE_FILE):
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_cache(cache):
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f)

def cache_image(url: str, filename: str) -> str:
    """Download image to the data folder's images/ if not already present.
    Returns a local /cached-image/<filename> URL, or the original on failure."""
    if not url:
        return url
    local_path = os.path.join(IMAGE_DIR, filename)
    if not os.path.exists(local_path):
        try:
            r = fetch_with_progress(url, timeout=15)
            r.raise_for_status()
            with open(local_path, "wb") as f:
                f.write(r.content)
        except Exception as e:
            file_log.warning("Artwork not saved for %s: %s", filename, e)
            return url
    return f"/cached-image/{filename}"

def fetch_pokemon_data(species_id, cache):
    key = str(species_id)
    if key in cache:
        return cache[key]

    try:
        # Main pokemon endpoint (types, sprites, abilities, stats, moves)
        r1 = fetch_with_progress(f"{POKEAPI_BASE}/pokemon/{species_id}", timeout=10)
        r1.raise_for_status()
        poke = r1.json()

        # Species endpoint (flavour text, genus, gender rate)
        r2 = fetch_with_progress(f"{POKEAPI_BASE}/pokemon-species/{species_id}", timeout=10)
        r2.raise_for_status()
        species = r2.json()

        # Pick English flavour text
        flavour = ""
        for entry in species.get("flavor_text_entries", []):
            if entry["language"]["name"] == "en":
                flavour = entry["flavor_text"].replace("\n", " ").replace("\f", " ")
                break

        # Pick English genus
        genus = ""
        for g in species.get("genera", []):
            if g["language"]["name"] == "en":
                genus = g["genus"]
                break

        raw_sprite_hd = (
            poke["sprites"]["other"]["official-artwork"]["front_default"]
            or poke["sprites"]["front_default"]
        )
        raw_sprite_shiny = (
            poke["sprites"]["other"]["official-artwork"].get("front_shiny")
            or poke["sprites"]["front_shiny"]
        )

        # Cache images locally
        sprite_hd    = cache_image(raw_sprite_hd,    f"{species_id}_hd.png")
        sprite_shiny = cache_image(raw_sprite_shiny, f"{species_id}_shiny.png")

        data = {
            "id": species_id,
            "name": poke["name"],
            "types": [t["type"]["name"] for t in poke["types"]],
            "sprite_hd":       sprite_hd,
            "sprite_shiny_hd": sprite_shiny,
            "abilities": [
                {"name": a["ability"]["name"], "hidden": a["is_hidden"]}
                for a in poke["abilities"]
            ],
            "base_stats": {s["stat"]["name"]: s["base_stat"] for s in poke["stats"]},
            "height": poke["height"],
            "weight": poke["weight"],
            "flavour_text": flavour,
            "genus": genus,
            "base_experience": poke["base_experience"],
            "growth_rate": species.get("growth_rate", {}).get("name", "medium-fast"),
            "gender_rate": species.get("gender_rate", -1),  # -1=genderless, 0=male only, 8=female only, else ratio
        }

        cache[key] = data
        save_cache(cache)
        time.sleep(0.2)  # be polite to PokéAPI
        return data

    except Exception as e:
        net_log.warning("PokéAPI data for species %s not loaded: %s", species_id, e)
        return None

def fetch_move_data(move_id: int, cache: dict) -> dict | None:
    """Fetch name, type, damage class, power, accuracy, PP for a move by ID."""
    if move_id == 0:
        return None
    key = f"move:{move_id}"
    if key in cache:
        return cache[key]

    try:
        r = fetch_with_progress(f"{POKEAPI_BASE}/move/{move_id}", timeout=10)
        r.raise_for_status()
        m = r.json()

        # English name
        name = m["name"]  # fallback: slug
        for n in m.get("names", []):
            if n["language"]["name"] == "en":
                name = n["name"]
                break

        # English effect (short preferred)
        effect = ""
        for e in m.get("effect_entries", []):
            if e["language"]["name"] == "en":
                effect = e.get("short_effect") or e.get("effect") or ""
                # Replace $effect_chance placeholder if present
                chance = m.get("effect_chance")
                if chance and "$effect_chance" in effect:
                    effect = effect.replace("$effect_chance", str(chance))
                break
        # Fallback to flavour text
        if not effect:
            for ft in m.get("flavor_text_entries", []):
                if ft["language"]["name"] == "en":
                    effect = ft["flavor_text"].replace("\n", " ").replace("\f", " ")
                    break

        data = {
            "id":           move_id,
            "name":         name,
            "type":         m["type"]["name"],
            "damage_class": m["damage_class"]["name"],
            "power":        m.get("power"),
            "accuracy":     m.get("accuracy"),
            "pp":           m.get("pp"),
            "effect":       effect,
        }

        cache[key] = data
        save_cache(cache)
        time.sleep(0.15)
        return data

    except Exception as e:
        net_log.warning("PokéAPI data for move %s not loaded: %s", move_id, e)
        return None

def fetch_ability_data(ability_name: str, cache: dict) -> dict | None:
    """Fetch English description for an ability. Cached under ability:<name>."""
    key = f"ability:{ability_name}"
    if key in cache:
        return cache[key]
    try:
        r = fetch_with_progress(f"{POKEAPI_BASE}/ability/{ability_name}", timeout=10)
        r.raise_for_status()
        a = r.json()

        # English display name
        display_name = ability_name
        for n in a.get("names", []):
            if n["language"]["name"] == "en":
                display_name = n["name"]
                break

        # English effect (short effect preferred, falls back to full)
        effect = ""
        for e in a.get("effect_entries", []):
            if e["language"]["name"] == "en":
                effect = e.get("short_effect") or e.get("effect") or ""
                break

        data = {"name": display_name, "effect": effect}
        cache[key] = data
        save_cache(cache)
        time.sleep(0.15)
        return data
    except Exception as e:
        net_log.warning("PokéAPI data for ability %s not loaded: %s", ability_name, e)
        return None


# ---------------------------------------------------------------------------
# Item ID translation tables for Gen 2, 3, and 4
# ---------------------------------------------------------------------------
# ALL generations use different internal item numbering from PokéAPI.
# We map each gen's internal ID to a PokéAPI item slug (name-based lookup).
# Only holdable items are included — key items, TMs, balls are excluded.
# Sources: pret decompilations (pokeemerald, pokeheartgold) cross-referenced
#          with the PokéAPI item CSV (github.com/PokeAPI/pokeapi/data/v2/csv/items.csv).
#
# NOTE on Gen 5-7: Also use shifted numbering vs PokéAPI. When real files are
# tested and offsets confirmed, add GEN5_ITEM_SLUGS here and extend
# translate_item_id. For now they fall through to None — no incorrect data shown.

# Gen 2 (Gold/Silver/Crystal) internal item ID -> PokéAPI slug
# Source: PKHeX text_ItemsG2_en.txt, each name matched to an item in PokéAPI's item list.
# TMs/HMs (191-249) are left out because they can't be held.
GEN2_ITEM_SLUGS = {
    1: "master-ball", 2: "ultra-ball", 3: "bright-powder", 4: "great-ball",
    5: "poke-ball", 7: "bicycle", 8: "moon-stone", 9: "antidote",
    10: "burn-heal", 11: "ice-heal", 12: "awakening", 13: "paralyze-heal",
    14: "full-restore", 15: "max-potion", 16: "hyper-potion", 17: "super-potion",
    18: "potion", 19: "escape-rope", 20: "repel", 21: "max-elixir",
    22: "fire-stone", 23: "thunder-stone", 24: "water-stone", 26: "hp-up",
    27: "protein", 28: "iron", 29: "carbos", 30: "lucky-punch",
    31: "calcium", 32: "rare-candy", 33: "x-accuracy", 34: "leaf-stone",
    35: "metal-powder", 36: "nugget", 37: "poke-doll", 38: "full-heal",
    39: "revive", 40: "max-revive", 41: "guard-spec", 42: "super-repel",
    43: "max-repel", 44: "dire-hit", 46: "fresh-water", 47: "soda-pop",
    48: "lemonade", 49: "x-attack", 51: "x-defense", 52: "x-speed",
    53: "x-sp-atk", 54: "coin-case", 57: "exp-share", 58: "old-rod",
    59: "good-rod", 60: "silver-leaf", 61: "super-rod", 62: "pp-up",
    63: "ether", 64: "max-ether", 65: "elixir", 66: "red-scale",
    67: "secret-potion", 68: "ss-ticket", 69: "mystery-egg", 70: "clear-bell",
    71: "silver-wing", 72: "moomoo-milk", 73: "quick-claw", 75: "gold-leaf",
    76: "soft-sand", 77: "sharp-beak", 81: "poison-barb", 82: "kings-rock",
    85: "red-apricorn", 86: "tiny-mushroom", 87: "big-mushroom", 88: "silver-powder",
    89: "blue-apricorn", 91: "amulet-coin", 92: "yellow-apricorn", 93: "green-apricorn",
    94: "cleanse-tag", 95: "mystic-water", 96: "twisted-spoon", 97: "white-apricorn",
    98: "black-belt", 99: "black-apricorn", 101: "pink-apricorn", 102: "black-glasses",
    103: "slowpoke-tail", 105: "stick", 106: "smoke-ball", 107: "never-melt-ice",
    108: "magnet", 110: "pearl", 111: "big-pearl", 112: "everstone",
    113: "spell-tag", 114: "rage-candy-bar", 116: "blue-card", 117: "miracle-seed",
    118: "thick-club", 119: "focus-band", 121: "energy-powder", 122: "energy-root",
    123: "heal-powder", 124: "revival-herb", 125: "hard-stone", 126: "lucky-egg",
    127: "card-key", 128: "machine-part", 130: "lost-item", 131: "stardust",
    132: "star-piece", 133: "basement-key", 134: "pass", 138: "charcoal",
    139: "berry-juice", 140: "scope-lens", 143: "metal-coat", 144: "dragon-fang",
    146: "leftovers", 151: "dragon-scale", 156: "sacred-ash", 157: "heavy-ball",
    159: "level-ball", 160: "lure-ball", 161: "fast-ball", 163: "light-ball",
    164: "friend-ball", 165: "moon-ball", 166: "love-ball", 169: "sun-stone",
    172: "up-grade", 175: "squirt-bottle", 177: "park-ball", 178: "rainbow-wing",
}

# Gen 2 items with no PokéAPI entry (Gen 2-only berries, bows, mail).
# Their modern stand-ins have different effects, so name and effect are kept here.
GEN2_LEGACY_ITEMS = {
    74: {"name": "PSNCureBerry", "effect": "Held: cures poison."},
    78: {"name": "PRZCureBerry", "effect": "Held: cures paralysis."},
    79: {"name": "Burnt Berry", "effect": "Held: thaws a frozen Pokémon."},
    80: {"name": "Ice Berry", "effect": "Held: cures a burn."},
    83: {"name": "Bitter Berry", "effect": "Held: cures confusion."},
    84: {"name": "Mint Berry", "effect": "Held: wakes a sleeping Pokémon."},
    104: {"name": "Pink Bow", "effect": "Held: powers up Normal-type moves."},
    109: {"name": "MiracleBerry", "effect": "Held: cures any status problem."},
    150: {"name": "MysteryBerry", "effect": "Held: restores 5 PP."},
    152: {"name": "Berserk Gene", "effect": "Held: sharply raises Attack, but confuses the holder."},
    158: {"name": "Flower Mail", "effect": "Holds a letter."},
    170: {"name": "Polkadot Bow", "effect": "Held: powers up Normal-type moves."},
    173: {"name": "Berry", "effect": "Held: restores 10 HP."},
    174: {"name": "Gold Berry", "effect": "Held: restores 30 HP."},
    181: {"name": "Surf Mail", "effect": "Holds a letter."},
    182: {"name": "Litebluemail", "effect": "Holds a letter."},
    183: {"name": "Portraitmail", "effect": "Holds a letter."},
    184: {"name": "Lovely Mail", "effect": "Holds a letter."},
    185: {"name": "Eon Mail", "effect": "Holds a letter."},
    186: {"name": "Morph Mail", "effect": "Holds a letter."},
    187: {"name": "Bluesky Mail", "effect": "Holds a letter."},
    188: {"name": "Music Mail", "effect": "Holds a letter."},
    189: {"name": "Mirage Mail", "effect": "Holds a letter."},
}

# Gen 3 (RS/E/FR/LG) internal item ID -> PokéAPI slug
# Source: pret/pokefirered include/constants/items.h (confirmed against Primeape FRLG file:
#   item field=182, FRLG ITEM_EXP_SHARE=182, correctly maps to 'exp-share').
# Previous table was wrong: berries were scrambled and held items were shifted by -9.
GEN3_ITEM_SLUGS = {
    # Berries (133-175) — Gen3 FRLG internal order from pret/pokefirered
    133:"cheri-berry",   134:"chesto-berry",  135:"pecha-berry",
    136:"rawst-berry",   137:"aspear-berry",  138:"leppa-berry",
    139:"oran-berry",    140:"persim-berry",  141:"lum-berry",
    142:"sitrus-berry",  143:"figy-berry",    144:"wiki-berry",
    145:"mago-berry",    146:"aguav-berry",   147:"iapapa-berry",
    148:"razz-berry",    149:"bluk-berry",    150:"nanab-berry",
    151:"wepear-berry",  152:"pinap-berry",   153:"pomeg-berry",
    154:"kelpsy-berry",  155:"qualot-berry",  156:"hondew-berry",
    157:"grepa-berry",   158:"tamato-berry",  159:"cornn-berry",
    160:"magost-berry",  161:"rabuta-berry",  162:"nomel-berry",
    163:"spelon-berry",  164:"pamtre-berry",  165:"watmel-berry",
    166:"durin-berry",   167:"belue-berry",   168:"liechi-berry",
    169:"ganlon-berry",  170:"salac-berry",   171:"petaya-berry",
    172:"apicot-berry",  173:"lansat-berry",  174:"starf-berry",
    175:"enigma-berry",
    # 176-178: UNUSED_BERRY_1/2/3 — no slug, omitted
    # Held items (179-225) — pret/pokefirered FRLG internal IDs
    179:"bright-powder", 180:"white-herb",    181:"macho-brace",
    182:"exp-share",     183:"quick-claw",    184:"soothe-bell",
    185:"mental-herb",   186:"choice-band",   187:"kings-rock",
    188:"silver-powder", 189:"amulet-coin",   190:"cleanse-tag",
    191:"soul-dew",      192:"deep-sea-tooth",193:"deep-sea-scale",
    194:"smoke-ball",    195:"everstone",     196:"focus-band",
    197:"lucky-egg",     198:"scope-lens",    199:"metal-coat",
    200:"leftovers",     201:"dragon-scale",  202:"light-ball",
    203:"soft-sand",     204:"hard-stone",    205:"miracle-seed",
    206:"black-glasses", 207:"black-belt",    208:"magnet",
    209:"mystic-water",  210:"sharp-beak",    211:"poison-barb",
    212:"never-melt-ice",213:"spell-tag",     214:"twisted-spoon",
    215:"charcoal",      216:"dragon-fang",   217:"silk-scarf",
    218:"up-grade",      219:"shell-bell",    220:"sea-incense",
    221:"lax-incense",   222:"lucky-punch",   223:"metal-powder",
    224:"thick-club",    225:"stick",
}

# Gen 4 (DPPt / HGSS) internal item ID -> PokéAPI slug
# Gen4 item IDs do NOT match PokéAPI — they're offset by ~23 in the held-item
# range because Gen4 inserted additional items before the holdable item block.
# Confirmed: Gen4 internal 216 (Exp Share) → PokéAPI 193 (exp-share).
# Source: pret/pokeheartgold include/constants/items.h cross-referenced with
#         PokeAPI/pokeapi data/v2/csv/items.csv.
# Berries (149-212): Gen4 internal berry IDs shifted vs PokéAPI berry IDs.
# Held items (213-327): all held items that appear in competitive / normal play.
GEN4_ITEM_SLUGS = {
    # Berries (Gen4 internal 149-212)
    149:"cheri-berry",    150:"chesto-berry",   151:"pecha-berry",
    152:"rawst-berry",    153:"aspear-berry",    154:"leppa-berry",
    155:"oran-berry",     156:"persim-berry",    157:"lum-berry",
    158:"sitrus-berry",   159:"figy-berry",      160:"wiki-berry",
    161:"mago-berry",     162:"aguav-berry",     163:"iapapa-berry",
    164:"razz-berry",     165:"bluk-berry",      166:"nanab-berry",
    167:"wepear-berry",   168:"pinap-berry",     169:"pomeg-berry",
    170:"kelpsy-berry",   171:"qualot-berry",    172:"hondew-berry",
    173:"grepa-berry",    174:"tamato-berry",    175:"cornn-berry",
    176:"magost-berry",   177:"rabuta-berry",    178:"nomel-berry",
    179:"spelon-berry",   180:"pamtre-berry",    181:"watmel-berry",
    182:"durin-berry",    183:"belue-berry",      184:"occa-berry",
    185:"passho-berry",   186:"wacan-berry",     187:"rindo-berry",
    188:"yache-berry",    189:"chople-berry",    190:"kebia-berry",
    191:"shuca-berry",    192:"coba-berry",      193:"payapa-berry",
    194:"tanga-berry",    195:"charti-berry",    196:"kasib-berry",
    197:"haban-berry",    198:"colbur-berry",    199:"babiri-berry",
    200:"chilan-berry",   201:"liechi-berry",    202:"ganlon-berry",
    203:"salac-berry",    204:"petaya-berry",    205:"apicot-berry",
    206:"lansat-berry",   207:"starf-berry",     208:"enigma-berry",
    209:"micle-berry",    210:"custap-berry",    211:"jaboca-berry",
    212:"rowap-berry",
    # Held items (Gen4 internal 213-327)
    213:"bright-powder",  214:"white-herb",      215:"macho-brace",
    216:"exp-share",      217:"quick-claw",      218:"soothe-bell",
    219:"mental-herb",    220:"choice-band",     221:"kings-rock",
    222:"silver-powder",  223:"amulet-coin",     224:"cleanse-tag",
    225:"soul-dew",       226:"deep-sea-tooth",  227:"deep-sea-scale",
    228:"smoke-ball",     229:"everstone",       230:"focus-band",
    231:"lucky-egg",      232:"scope-lens",      233:"metal-coat",
    234:"leftovers",      235:"dragon-scale",    236:"light-ball",
    237:"soft-sand",      238:"hard-stone",      239:"miracle-seed",
    240:"black-glasses",  241:"black-belt",      242:"magnet",
    243:"mystic-water",   244:"sharp-beak",      245:"poison-barb",
    246:"never-melt-ice", 247:"spell-tag",       248:"twisted-spoon",
    249:"charcoal",       250:"dragon-fang",     251:"silk-scarf",
    252:"up-grade",       253:"shell-bell",      254:"sea-incense",
    255:"lax-incense",    256:"lucky-punch",     257:"metal-powder",
    258:"thick-club",     259:"stick",
    260:"red-scarf",      261:"blue-scarf",      262:"pink-scarf",
    263:"green-scarf",    264:"yellow-scarf",
    265:"wide-lens",      266:"muscle-band",     267:"wise-glasses",
    268:"expert-belt",    269:"light-clay",      270:"life-orb",
    271:"power-herb",     272:"toxic-orb",       273:"flame-orb",
    274:"quick-powder",   275:"focus-sash",      276:"zoom-lens",
    277:"metronome",      278:"iron-ball",       279:"lagging-tail",
    280:"destiny-knot",   281:"black-sludge",    282:"icy-rock",
    283:"smooth-rock",    284:"heat-rock",       285:"damp-rock",
    286:"grip-claw",      287:"choice-scarf",    288:"sticky-barb",
    289:"power-bracer",   290:"power-belt",      291:"power-lens",
    292:"power-band",     293:"power-anklet",    294:"power-weight",
    295:"shed-shell",     296:"big-root",        297:"choice-specs",
    # Plates (298-313)
    298:"flame-plate",    299:"splash-plate",    300:"zap-plate",
    301:"meadow-plate",   302:"icicle-plate",    303:"fist-plate",
    304:"toxic-plate",    305:"earth-plate",     306:"sky-plate",
    307:"mind-plate",     308:"insect-plate",    309:"stone-plate",
    310:"spooky-plate",   311:"draco-plate",     312:"dread-plate",
    313:"iron-plate",
    # Incense (314-320)
    314:"odd-incense",    315:"rock-incense",    316:"full-incense",
    317:"wave-incense",   318:"rose-incense",    319:"luck-incense",
    320:"pure-incense",
    # Evolution-trigger held items (321-327)
    321:"protector",      322:"electirizer",     323:"magmarizer",
    324:"dubious-disc",   325:"reaper-cloth",    326:"razor-claw",
    327:"razor-fang",
    # Orbs (non-sequential internal IDs; 113 is Tea, not holdable)
    112:"griseous-orb",   135:"adamant-orb",     136:"lustrous-orb",
}

# Gen 3 internal species index -> National Dex number
# Gen 3 (RSE/FRLG) stores species as a game-internal index, NOT the national dex number.
# Kanto (1-151) and Johto (152-251) are 1:1 — NOT listed here (identity mapping).
# Internal indices 252-276 are OLD_UNOWN form sprites — map to Unown (national 201).
# Internal indices 277-411 are Hoenn mons in RSE's custom internal order.
# Source: pret/pokeemerald include/constants/species.h (SPECIES_TREECKO=277, SPECIES_TORCHIC=280, etc.)
# Confirmed empirically: 255-TORCHIC-G3-EM-L5.pk3 has species field=280, moves=Scratch/Growl, EXP=152 ✓
GEN3_INTERNAL_TO_NATIONAL = {
    # OLD_UNOWN forms (ghost slots, never exported as real mons by PKHeX)
    252:201,253:201,254:201,255:201,256:201,257:201,258:201,
    259:201,260:201,261:201,262:201,263:201,264:201,265:201,
    266:201,267:201,268:201,269:201,270:201,271:201,272:201,
    273:201,274:201,275:201,276:201,
    # Hoenn mons (pret/pokeemerald species.h)
    277:252,  # Treecko
    278:253,  # Grovyle
    279:254,  # Sceptile
    280:255,  # Torchic
    281:256,  # Combusken
    282:257,  # Blaziken
    283:258,  # Mudkip
    284:259,  # Marshtomp
    285:260,  # Swampert
    286:261,  # Poochyena
    287:262,  # Mightyena
    288:263,  # Zigzagoon
    289:264,  # Linoone
    290:265,  # Wurmple
    291:266,  # Silcoon
    292:267,  # Beautifly
    293:268,  # Cascoon
    294:269,  # Dustox
    295:270,  # Lotad
    296:271,  # Lombre
    297:272,  # Ludicolo
    298:273,  # Seedot
    299:274,  # Nuzleaf
    300:275,  # Shiftry
    301:290,  # Nincada
    302:291,  # Ninjask
    303:292,  # Shedinja
    304:276,  # Taillow
    305:277,  # Swellow
    306:285,  # Shroomish
    307:286,  # Breloom
    308:327,  # Spinda
    309:278,  # Wingull
    310:279,  # Pelipper
    311:283,  # Surskit
    312:284,  # Masquerain
    313:320,  # Wailmer
    314:321,  # Wailord
    315:300,  # Skitty
    316:301,  # Delcatty
    317:352,  # Kecleon
    318:343,  # Baltoy
    319:344,  # Claydol
    320:299,  # Nosepass
    321:324,  # Torkoal
    322:302,  # Sableye
    323:339,  # Barboach
    324:340,  # Whiscash
    325:370,  # Luvdisc
    326:341,  # Corphish
    327:342,  # Crawdaunt
    328:349,  # Feebas
    329:350,  # Milotic
    330:318,  # Carvanha
    331:319,  # Sharpedo
    332:328,  # Trapinch
    333:329,  # Vibrava
    334:330,  # Flygon
    335:296,  # Makuhita
    336:297,  # Hariyama
    337:309,  # Electrike
    338:310,  # Manectric
    339:322,  # Numel
    340:323,  # Camerupt
    341:363,  # Spheal
    342:364,  # Sealeo
    343:365,  # Walrein
    344:331,  # Cacnea
    345:332,  # Cacturne
    346:361,  # Snorunt
    347:362,  # Glalie
    348:337,  # Lunatone
    349:338,  # Solrock
    350:298,  # Azurill
    351:325,  # Spoink
    352:326,  # Grumpig
    353:311,  # Plusle
    354:312,  # Minun
    355:303,  # Mawile
    356:307,  # Meditite
    357:308,  # Medicham
    358:333,  # Swablu
    359:334,  # Altaria
    # 360:360  Wynaut — identity, not listed
    361:355,  # Duskull
    362:356,  # Dusclops
    363:315,  # Roselia
    364:287,  # Slakoth
    365:288,  # Vigoroth
    366:289,  # Slaking
    367:316,  # Gulpin
    368:317,  # Swalot
    369:357,  # Tropius
    370:293,  # Whismur
    371:294,  # Loudred
    372:295,  # Exploud
    373:366,  # Clamperl
    374:367,  # Huntail
    375:368,  # Gorebyss
    376:359,  # Absol
    377:353,  # Shuppet
    378:354,  # Banette
    379:336,  # Seviper
    380:335,  # Zangoose
    381:369,  # Relicanth
    382:304,  # Aron
    383:305,  # Lairon
    384:306,  # Aggron
    385:351,  # Castform
    386:313,  # Volbeat
    387:314,  # Illumise
    388:345,  # Lileep
    389:346,  # Cradily
    390:347,  # Anorith
    391:348,  # Armaldo
    392:280,  # Ralts
    393:281,  # Kirlia
    394:282,  # Gardevoir
    395:371,  # Bagon
    396:372,  # Shelgon
    397:373,  # Salamence
    398:374,  # Beldum
    399:375,  # Metang
    400:376,  # Metagross
    401:377,  # Regirock
    402:378,  # Regice
    403:379,  # Registeel
    404:382,  # Kyogre
    405:383,  # Groudon
    406:384,  # Rayquaza
    407:380,  # Latias
    408:381,  # Latios
    409:385,  # Jirachi
    410:386,  # Deoxys
    411:358,  # Chimecho
}

def translate_item_id(item_id: int, generation: int):
    """Translate a generation-internal item ID to a PokéAPI-compatible identifier.
    Returns a slug string for all generations, or None if unknown/no item.
    Gen 5-7 item IDs also differ from PokéAPI but no verified table exists yet —
    returns None (no item shown) rather than showing the wrong item."""
    if generation <= 1 or item_id == 0:
        return None
    if generation == 2:
        return GEN2_ITEM_SLUGS.get(item_id, None)
    if generation == 3:
        return GEN3_ITEM_SLUGS.get(item_id, None)
    if generation == 4:
        return GEN4_ITEM_SLUGS.get(item_id, None)
    # Gen 5-7: item IDs also differ from PokéAPI (unverified offsets).
    # Return None rather than risk displaying wrong item names.
    return None


def enrich_moves(move_ids: list, cache: dict) -> list:
    """Return list of move dicts for the four move slots (skipping 0s and invalid IDs)."""
    MAX_VALID_MOVE = 826
    result = []
    for mid in move_ids:
        if mid == 0 or mid > MAX_VALID_MOVE:
            result.append(None)
        else:
            result.append(fetch_move_data(mid, cache))
    return result

ITEM_NAMES_BY_GEN = {2: GEN2_ITEM_NAMES, 3: GEN3_ITEM_NAMES, 4: GEN4_ITEM_NAMES}

# PokéAPI version groups with in-game item descriptions, oldest first.
# Gen 2 has none in PokéAPI, so Gen 2 items use the oldest description available.
VERSION_GROUPS_BY_GEN = {
    3: ["ruby-sapphire", "emerald", "firered-leafgreen", "colosseum", "xd"],
    4: ["diamond-pearl", "platinum", "heartgold-soulsilver"],
}
ORIGIN_VERSION_GROUP = {
    "Ruby": "ruby-sapphire", "Sapphire": "ruby-sapphire", "Emerald": "emerald",
    "FireRed": "firered-leafgreen", "LeafGreen": "firered-leafgreen",
    "Colosseum": "colosseum", "XD": "xd",
    "Diamond": "diamond-pearl", "Pearl": "diamond-pearl", "Platinum": "platinum",
    "HeartGold": "heartgold-soulsilver", "SoulSilver": "heartgold-soulsilver",
}
ALL_VERSION_GROUPS = [
    "ruby-sapphire", "emerald", "firered-leafgreen", "colosseum", "xd",
    "diamond-pearl", "platinum", "heartgold-soulsilver", "black-white", "black-2-white-2",
    "x-y", "omega-ruby-alpha-sapphire", "sun-moon", "ultra-sun-ultra-moon",
]

def original_game_description(flavor: dict, generation: int, origin_game: str | None) -> str | None:
    """Pick the in-game description from the file's own game, else its generation, else the oldest."""
    gen_groups = VERSION_GROUPS_BY_GEN.get(generation, [])
    origin_group = ORIGIN_VERSION_GROUP.get(origin_game or "")
    preferred = ([origin_group] if origin_group in gen_groups else []) + gen_groups + ALL_VERSION_GROUPS
    for group in preferred:
        if flavor.get(group):
            return flavor[group]
    return None

def resolve_held_item(item_id: int, generation: int, cache: dict, origin_game: str | None = None) -> dict | None:
    """Return {name, effect} for a file's held item, or None if there is none or it's unknown.
    Names and descriptions come from the file's own game where known, not today's games.
    Gen 2-only items resolve locally; everything else goes through PokéAPI."""
    if generation == 2 and item_id in GEN2_LEGACY_ITEMS:
        return dict(GEN2_LEGACY_ITEMS[item_id])
    translated = translate_item_id(item_id, generation)
    data = fetch_item_data(translated, cache) if translated else None
    if not data:
        return None
    name = ITEM_NAMES_BY_GEN.get(generation, {}).get(item_id) or data["name"]
    effect = original_game_description(data.get("flavor", {}), generation, origin_game) or data["effect"]
    return {"name": name, "effect": effect}

def fetch_item_data(item_id, cache: dict) -> dict | None:
    """Fetch English name and description for a held item.
    item_id can be an int (Gen4+ direct PokéAPI ID) or a slug string (Gen2/3).
    Cached under item:{item_id}. Returns None for item_id 0 or None."""
    if not item_id:
        return None
    key = f"item:{item_id}"
    # Entries cached before per-game descriptions were stored have no "flavor"; refetch those once.
    if key in cache and "flavor" in cache[key]:
        return cache[key]
    try:
        r = fetch_with_progress(f"{POKEAPI_BASE}/item/{item_id}", timeout=10)
        r.raise_for_status()
        it = r.json()

        name = it.get("name", "")
        for n in it.get("names", []):
            if n["language"]["name"] == "en":
                name = n["name"]
                break

        effect = ""
        for e in it.get("effect_entries", []):
            if e["language"]["name"] == "en":
                effect = e.get("short_effect") or e.get("effect") or ""
                break
        # In-game descriptions, one per version group (e.g. "firered-leafgreen").
        flavor = {}
        for ft in it.get("flavor_text_entries", []):
            if ft["language"]["name"] == "en":
                text = ft.get("text", "").replace("­\n", "").replace("­", "")
                flavor[ft["version_group"]["name"]] = " ".join(text.split())
        if not effect and flavor:
            effect = next(iter(flavor.values()))

        data = {"name": name, "effect": effect, "flavor": flavor}
        cache[key] = data
        save_cache(cache)
        time.sleep(0.15)
        return data
    except Exception as e:
        net_log.warning("PokéAPI data for item %s not loaded: %s", item_id, e)
        return None


def fetch_evo_chain(species_id: int, cache: dict) -> list:
    """Return evolution chain as ordered list of dicts: [{id, name, min_level, trigger}].
    Cached under evo:<species_id>."""
    key = f"evo:{species_id}"
    if key in cache:
        return cache[key]

    try:
        # Get species to find evo chain URL
        r1 = fetch_with_progress(f"{POKEAPI_BASE}/pokemon-species/{species_id}", timeout=10)
        r1.raise_for_status()
        chain_url = r1.json()["evolution_chain"]["url"]

        r2 = fetch_with_progress(chain_url, timeout=10)
        r2.raise_for_status()
        chain_data = r2.json()["chain"]

        def parse_chain(node, result):
            sid = int(node["species"]["url"].rstrip("/").split("/")[-1])
            name = node["species"]["name"]
            # Get evolution details for how this stage is reached
            details = node.get("evolution_details", [])
            trigger = None
            min_level = None
            item = None
            if details:
                d = details[0]
                trigger = d.get("trigger", {}).get("name")
                min_level = d.get("min_level")
                if d.get("item"): item = d["item"]["name"]
                if d.get("held_item"): item = d["held_item"]["name"]
            result.append({"id": sid, "name": name, "min_level": min_level,
                           "trigger": trigger, "item": item})
            for child in node.get("evolves_to", []):
                parse_chain(child, result)
            return result

        chain = parse_chain(chain_data, [])

        # Cache the HD sprite for each evo chain member so they work offline.
        # Uses the same naming as fetch_pokemon_data: {id}_hd.png
        for member in chain:
            sid = member["id"]
            img_path = os.path.join(IMAGE_DIR, f"{sid}_hd.png")
            if not os.path.exists(img_path):
                sprite_url = f"https://raw.githubusercontent.com/PokeAPI/sprites/master/sprites/pokemon/other/official-artwork/{sid}.png"
                cache_image(sprite_url, f"{sid}_hd.png")

        cache[key] = chain
        save_cache(cache)
        time.sleep(0.15)
        return chain

    except Exception as e:
        net_log.warning("Evolution chain for species %s not loaded: %s", species_id, e)
        return []

# ---------------------------------------------------------------------------
# Gen 1 & 2 shared utilities
# ---------------------------------------------------------------------------

# Gen 1/2 character encoding (0x50 = terminator, 0x7F = space)
GEN12_CHAR_MAP = {
    0x50: None, 0x7F: ' ',
    0x80:'A',0x81:'B',0x82:'C',0x83:'D',0x84:'E',0x85:'F',0x86:'G',0x87:'H',
    0x88:'I',0x89:'J',0x8A:'K',0x8B:'L',0x8C:'M',0x8D:'N',0x8E:'O',0x8F:'P',
    0x90:'Q',0x91:'R',0x92:'S',0x93:'T',0x94:'U',0x95:'V',0x96:'W',0x97:'X',
    0x98:'Y',0x99:'Z',
    0xA0:'a',0xA1:'b',0xA2:'c',0xA3:'d',0xA4:'e',0xA5:'f',0xA6:'g',0xA7:'h',
    0xA8:'i',0xA9:'j',0xAA:'k',0xAB:'l',0xAC:'m',0xAD:'n',0xAE:'o',0xAF:'p',
    0xB0:'q',0xB1:'r',0xB2:'s',0xB3:'t',0xB4:'u',0xB5:'v',0xB6:'w',0xB7:'x',
    0xB8:'y',0xB9:'z',
    0xF6:'0',0xF7:'1',0xF8:'2',0xF9:'3',0xFA:'4',
    0xFB:'5',0xFC:'6',0xFD:'7',0xFE:'8',0xFF:'9',
}

def decode_gen12_string(data: bytes) -> str:
    result = []
    for b in data:
        if b == 0x50:
            break
        ch = GEN12_CHAR_MAP.get(b)
        if ch:
            result.append(ch)
    return ''.join(result).strip()

# Gen 1 internal species index -> national dex number
GEN1_SPECIES_MAP = {
    0x99:1,0x09:2,0x9A:3,0xB0:4,0xB2:5,0xB4:6,0xB1:7,0xB3:8,0x1C:9,
    0x7B:10,0x7C:11,0x7D:12,0x70:13,0x71:14,0x72:15,0x24:16,0x96:17,
    0x97:18,0xA5:19,0xA6:20,0x05:21,0x23:22,0x6C:23,0x2D:24,0x54:25,
    0x55:26,0x60:27,0x61:28,0x0F:29,0xA8:30,0x10:31,0x03:32,0xA7:33,
    0x07:34,0x04:35,0x8E:36,0x52:37,0x53:38,0x64:39,0x65:40,0x6B:41,
    0x82:42,0xB9:43,0xBA:44,0xBB:45,0x6D:46,0x2E:47,0x41:48,0x77:49,
    0x3B:50,0x76:51,0x4D:52,0x90:53,0x2F:54,0x80:55,0x39:56,0x75:57,
    0x21:58,0x14:59,0x47:60,0x6E:61,0x6F:62,0x94:63,0x26:64,0x95:65,
    0x6A:66,0x29:67,0x7E:68,0xBC:69,0xBD:70,0xBE:71,0x18:72,0x9B:73,
    0xA9:74,0x27:75,0x31:76,0xA3:77,0xA4:78,0x25:79,0x08:80,0xAD:81,
    0x36:82,0x40:83,0x46:84,0x74:85,0x3A:86,0x78:87,0x0D:88,0x88:89,
    0x17:90,0x8B:91,0x19:92,0x93:93,0x0E:94,0x22:95,0x30:96,0x81:97,
    0x4E:98,0x8A:99,0x06:100,0x8D:101,0x0C:102,0x0A:103,0x11:104,0x91:105,
    0x2B:106,0x2C:107,0x0B:108,0x37:109,0x8F:110,0x12:111,0x01:112,
    0x28:113,0x1E:114,0x02:115,0x5C:116,0x5D:117,0x9D:118,0x9E:119,
    0x1B:120,0x98:121,0x2A:122,0x1A:123,0x48:124,0x35:125,0x33:126,
    0x1D:127,0x3C:128,0x85:129,0x16:130,0x13:131,0x4C:132,0x69:133,
    0x68:134,0x67:135,0x66:136,0xAA:137,0x62:138,0x63:139,0x5A:140,
    0x5B:141,0xAB:142,0x84:143,0x4A:144,0x4B:145,0x49:146,0x58:147,
    0x59:148,0x42:149,0x83:150,0x15:151,
}

def dv_shiny(dv_word: int) -> bool:
    """A Gen 1/2 pokemon is shiny if Def=Spd=Spc=10 and Atk in {2,3,6,7,10,11,14,15}."""
    atk  = (dv_word >> 12) & 0xF
    def_ = (dv_word >>  8) & 0xF
    spd  = (dv_word >>  4) & 0xF
    spc  = (dv_word >>  0) & 0xF
    return def_ == 10 and spd == 10 and spc == 10 and atk in (2,3,6,7,10,11,14,15)

def gb_gender(atk_dv: int, gender_rate: int) -> str:
    """Gen 1/2 gender for a mixed-gender species (PokéAPI gender_rate 1-7, in eighths female).
    Female when the Attack DV is at or below PKHeX's threshold (gender value >> 4):
    1/8 female -> DV 0-1, 1/4 -> 0-3, 1/2 -> 0-7, 3/4 -> 0-11."""
    threshold = {1: 1, 2: 3, 4: 7, 6: 11}.get(gender_rate, 7)
    return "female" if atk_dv <= threshold else "male"

def dv_hp(dv_word: int) -> int:
    """Derive HP DV from other DVs."""
    atk  = (dv_word >> 12) & 0xF
    def_ = (dv_word >>  8) & 0xF
    spd  = (dv_word >>  4) & 0xF
    spc  = (dv_word >>  0) & 0xF
    return ((atk & 1) << 3) | ((def_ & 1) << 2) | ((spd & 1) << 1) | (spc & 1)

# ---------------------------------------------------------------------------
# Gen 1 parser (.pk1 — 55 bytes from PKHeX export)
# PKHeX layout: 33 bytes box data, then 11 bytes OT name, 11 bytes nickname
# ---------------------------------------------------------------------------

def parse_pk1(data: bytes) -> dict:
    """Parse a PKHeX-exported .pk1 file.
    Confirmed layout from real Blue/Red file (69 bytes):
      0x00: list-count prefix byte (0x01), skip
      0x01: species internal index (needs GEN1_SPECIES_MAP lookup)
      0x06: level
      0x0B-0x0E: moves (4 x 1 byte)
      0x0F-0x10: OT ID (big-endian)
      0x11-0x13: EXP (3 bytes big-endian)
      0x14-0x1D: Stat EXP (5 x 2 bytes big-endian: HP,ATK,DEF,SPD,SPC)
      0x1E-0x1F: DV word (big-endian: Atk[15:12] Def[11:8] Spd[7:4] Spc[3:0])
      0x20-0x23: PP 1-4 (lower 6 bits = current PP)
      0x2F-0x38: OT name (up to 10 bytes, 0x50 terminated)
      0x3A-0x44: Nickname (up to 11 bytes, 0x50 terminated)
    """
    if len(data) < 33:
        return None

    species_internal = data[0x01]
    species = GEN1_SPECIES_MAP.get(species_internal)
    if not species:
        return None

    level    = data[0x06]
    moves    = [data[0x0B], data[0x0C], data[0x0D], data[0x0E]]
    ot_id    = struct.unpack_from('>H', data, 0x0F)[0]
    exp      = (data[0x11] << 16) | (data[0x12] << 8) | data[0x13]
    pp       = [data[0x20] & 0x3F, data[0x21] & 0x3F,
                data[0x22] & 0x3F, data[0x23] & 0x3F]
    dv_word  = struct.unpack_from('>H', data, 0x1E)[0]
    atk_dv   = (dv_word >> 12) & 0xF
    def_dv   = (dv_word >>  8) & 0xF
    spd_dv   = (dv_word >>  4) & 0xF
    spc_dv   = (dv_word >>  0) & 0xF
    hp_dv    = dv_hp(dv_word)
    shiny    = dv_shiny(dv_word)

    ot_name  = decode_gen12_string(data[0x2F:0x3A]) if len(data) > 0x2F else ""
    nickname = decode_gen12_string(data[0x3A:0x45]) if len(data) > 0x3A else ""

    return {
        "filename": "",
        "pid": 0,
        "generation": 1,
        "gender": None,  # enriched after PokéAPI fetch using ATK DV + gender_rate
        "origin_game": "Red / Blue / Yellow",
        "species_id": species,
        "nickname": nickname,
        "ot_name": ot_name,
        "ot_id": ot_id,
        "ot_sid": 0,
        "level": level,
        "nature": None,
        "shiny": shiny,
        "is_egg": False,
        "experience": exp,
        "friendship": 0,
        "moves": moves,
        "pp": pp,
        "ivs": {
            "hp": hp_dv, "attack": atk_dv, "defense": def_dv,
            "speed": spd_dv, "sp_atk": spc_dv, "sp_def": spc_dv
        },
        "evs": {"hp": 0, "attack": 0, "defense": 0, "speed": 0, "sp_atk": 0, "sp_def": 0},
    }

# ---------------------------------------------------------------------------
# Gen 2 parser (.pk2 — 54 bytes from PKHeX export)
# PKHeX layout: 32 bytes box data, then 11 bytes OT name, 11 bytes nickname
# ---------------------------------------------------------------------------

def parse_pk2(data: bytes) -> dict:
    """Parse a PKHeX-exported .pk2 file. Two formats detected by file size:

    PARTY format (73 bytes) — PKHeX list format (PokeCrypto.SIZE_2ULIST):
      0x00: list count (0x01), 0x01: list species (0xFD = egg), 0x02: 0xFF terminator
      0x03-0x32: 48-byte party struct (PKHeX PK2), so struct offset + 3:
        0x03: species, 0x04: held item, 0x05-0x08: moves
        0x09-0x0A: OT ID (big-endian), 0x0B-0x0D: EXP (3 bytes big-endian)
        0x18-0x19: DV word (big-endian), 0x1A-0x1D: PP (lower 6 bits)
        0x1E: friendship, 0x22: level
      0x33-0x3D: OT name (11 bytes, 0x50 terminated)
      0x3E-0x48: Nickname (11 bytes, 0x50 terminated)

    BOX format (55 bytes) — confirmed from real Silver Sudowoodo:
      0x00-0x0A: OT name (11 bytes, 0x50 terminated)
      0x0B-0x15: Nickname (11 bytes, 0x50 terminated)
      0x16: padding (0x00)
      0x17: species (national dex)
      0x18: held item
      0x19-0x1C: moves (4 x 1 byte)
      0x1D-0x1E: OT ID (big-endian)
      0x1F-0x21: EXP (3 bytes big-endian)
      0x22-0x2B: Stat EXP (5 x 2 bytes)
      0x2C-0x2D: DV word (big-endian)
      0x2E-0x31: PP (4 bytes, lower 6 bits)
      0x32: friendship
      0x36 (last byte): level (PKHeX appends this)
    """
    if len(data) < 34:
        return None

    if len(data) >= 70:
        # PARTY format
        species_byte = data[0x01]
        is_egg_g2 = (species_byte == 0xFD)  # 0xFD = Gen2 egg marker
        species    = data[0x03] if is_egg_g2 else species_byte
        held_item  = data[0x04]
        moves      = [0,0,0,0] if is_egg_g2 else [data[0x05], data[0x06], data[0x07], data[0x08]]
        ot_id      = struct.unpack_from('>H', data, 0x09)[0]
        exp        = (data[0x0B] << 16) | (data[0x0C] << 8) | data[0x0D]
        dv_word    = struct.unpack_from('>H', data, 0x18)[0]
        friendship = data[0x1E]
        level      = 1 if is_egg_g2 else data[0x22]
        pp         = [data[0x1A] & 0x3F, data[0x1B] & 0x3F,
                      data[0x1C] & 0x3F, data[0x1D] & 0x3F]
        ot_name    = decode_gen12_string(data[0x33:0x3E]) if len(data) > 0x33 else ""
        nickname   = "Egg" if is_egg_g2 else decode_gen12_string(data[0x3E:0x49]) if len(data) > 0x3E else ""
    else:
        # BOX format — no known egg format for Gen2 box, treat normally
        is_egg_g2  = False
        species    = data[0x17]
        held_item  = data[0x18]
        moves      = [data[0x19], data[0x1A], data[0x1B], data[0x1C]]
        ot_id      = struct.unpack_from('>H', data, 0x1D)[0]
        exp        = (data[0x1F] << 16) | (data[0x20] << 8) | data[0x21]
        dv_word    = struct.unpack_from('>H', data, 0x2C)[0]
        friendship = data[0x32]
        level      = data[-1]  # PKHeX appends level as last byte
        pp         = [data[0x2E] & 0x3F, data[0x2F] & 0x3F,
                      data[0x30] & 0x3F, data[0x31] & 0x3F]
        ot_name    = decode_gen12_string(data[0x00:0x0B])
        nickname   = decode_gen12_string(data[0x0B:0x16])

    if species == 0 or species > 251:
        return None

    atk_dv  = (dv_word >> 12) & 0xF
    def_dv  = (dv_word >>  8) & 0xF
    spd_dv  = (dv_word >>  4) & 0xF
    spc_dv  = (dv_word >>  0) & 0xF
    hp_dv   = dv_hp(dv_word)
    shiny   = dv_shiny(dv_word)

    return {
        "filename": "",
        "pid": 0,
        "generation": 2,
        "gender": None,  # enriched after PokéAPI fetch using ATK DV + gender_rate
        "origin_game": "Gold / Silver / Crystal",
        "species_id": species,
        "nickname": nickname,
        "ot_name": ot_name,
        "ot_id": ot_id,
        "ot_sid": 0,
        "level": level,
        "nature": None,
        "shiny": shiny,
        "is_egg": is_egg_g2,
        "experience": exp,
        "friendship": friendship,
        "moves": moves,
        "pp": pp,
        "ivs": {
            "hp": hp_dv, "attack": atk_dv, "defense": def_dv,
            "speed": spd_dv, "sp_atk": spc_dv, "sp_def": spc_dv
        },
        "evs": {"hp": 0, "attack": 0, "defense": 0, "speed": 0, "sp_atk": 0, "sp_def": 0},
        "held_item_id": held_item,
    }

# ---------------------------------------------------------------------------
# Gen 7 parser (.pk7 — 232 bytes, pre-decrypted PKHeX export)
# ---------------------------------------------------------------------------
# Identical format to pk6. Same offsets for all fields.
# Only difference: species range 1-809, and different origin game IDs.
# Sun=30, Moon=31, Ultra Sun=32, Ultra Moon=33
# Confirmed from real Sun, Moon, Ultra Sun, Ultra Moon files.

def parse_pk7(raw: bytes) -> dict:
    if len(raw) < 232:
        return None

    pv         = struct.unpack_from('<I', raw, 0)[0]
    species    = struct.unpack_from('<H', raw, 8)[0]
    if species == 0 or species > 809:
        return None

    held_item  = struct.unpack_from('<H', raw, 10)[0]
    ot_id      = struct.unpack_from('<H', raw, 12)[0]
    ot_sid     = struct.unpack_from('<H', raw, 14)[0]
    exp        = struct.unpack_from('<I', raw, 16)[0]
    friendship = raw[20]
    nature_id  = raw[28]
    nature     = NATURES_GEN3[nature_id % 25]

    ev_hp  = raw[30]; ev_atk = raw[31]; ev_def = raw[32]
    ev_spd = raw[33]; ev_spa = raw[34]; ev_spd2= raw[35]

    nickname   = decode_gen5_string(raw[64:], 12)
    moves      = struct.unpack_from('<4H', raw, 90)
    pp         = struct.unpack_from('<4B', raw, 98)

    iv_raw     = struct.unpack_from('<I', raw, 116)[0]
    iv_hp      = (iv_raw >> 0)  & 0x1F
    iv_atk     = (iv_raw >> 5)  & 0x1F
    iv_def     = (iv_raw >> 10) & 0x1F
    iv_spd     = (iv_raw >> 15) & 0x1F
    iv_spa     = (iv_raw >> 20) & 0x1F
    iv_spd2    = (iv_raw >> 25) & 0x1F
    is_egg     = bool((iv_raw >> 30) & 1)

    ot_name    = decode_gen5_string(raw[176:], 12)
    # 0xDD is met level + OT gender, not the current level. Party files (260 bytes)
    # store the level at 0xEC; box files (232 bytes) have none, so derive it from
    # EXP (corrected with the species' growth rate after the PokéAPI fetch).
    if len(raw) >= 260:
        level = raw[0xEC]
        level_from_exp_flag = False
    else:
        level = level_from_exp(exp, 'medium-fast')
        level_from_exp_flag = True

    GEN7_GAMES = {
        # Gen 7 games
        30: 'Sun', 31: 'Moon',
        32: 'Ultra Sun', 33: 'Ultra Moon',
        # Gen 6 games — Pokémon transferred via Pokémon Bank retain their origin
        24: 'X', 25: 'Y',
        26: 'Alpha Sapphire', 27: 'Omega Ruby',
    }
    origin_game = GEN7_GAMES.get(raw[223], f'Unknown (0x{raw[223]:02X})')
    shiny       = ((ot_id ^ ot_sid ^ (pv >> 16) ^ (pv & 0xFFFF)) < 8)

    return {
        "filename": "",
        "pid": pv,
        "generation": 7,
        "gender": {0:'male',1:'female',2:None}.get((raw[0x1D]>>1)&3, None),
        "origin_game": origin_game,
        "species_id": species,
        "nickname": nickname,
        "ot_name": ot_name,
        "ot_id": ot_id,
        "level": level,
        "level_from_exp": level_from_exp_flag,
        "nature": nature,
        "shiny": shiny,
        "is_egg": is_egg,
        "experience": exp,
        "friendship": friendship,
        "moves": list(moves),
        "pp": list(pp),
        "ivs": {
            "hp": iv_hp, "attack": iv_atk, "defense": iv_def,
            "speed": iv_spd, "sp_atk": iv_spa, "sp_def": iv_spd2
        },
        "evs": {
            "hp": ev_hp, "attack": ev_atk, "defense": ev_def,
            "speed": ev_spd, "sp_atk": ev_spa, "sp_def": ev_spd2
        },
        "held_item_id": held_item,
    }


# ---------------------------------------------------------------------------
# Gen 6 parser (.pk6 — 232 bytes, pre-decrypted PKHeX export)
# ---------------------------------------------------------------------------
# Confirmed offsets from real X, Y, Omega Ruby, Alpha Sapphire files.
# PKHeX exports already decrypted — read fixed offsets directly.
# File is always 232 bytes (single format, no party/box split).
# Gen6 uses standard UTF-16LE strings (null 0x0000 terminated).
# Species range: 1–721.

def parse_pk6(raw: bytes) -> dict:
    if len(raw) < 232:
        return None

    pv         = struct.unpack_from('<I', raw, 0)[0]
    species    = struct.unpack_from('<H', raw, 8)[0]
    if species == 0 or species > 721:
        return None

    held_item  = struct.unpack_from('<H', raw, 10)[0]
    ot_id      = struct.unpack_from('<H', raw, 12)[0]
    ot_sid     = struct.unpack_from('<H', raw, 14)[0]
    exp        = struct.unpack_from('<I', raw, 16)[0]
    friendship = raw[20]
    nature_id  = raw[28]
    nature     = NATURES_GEN3[nature_id % 25]

    ev_hp  = raw[30]; ev_atk = raw[31]; ev_def = raw[32]
    ev_spd = raw[33]; ev_spa = raw[34]; ev_spd2= raw[35]

    nickname   = decode_gen5_string(raw[64:], 12)
    moves      = struct.unpack_from('<4H', raw, 90)
    pp         = struct.unpack_from('<4B', raw, 98)

    iv_raw     = struct.unpack_from('<I', raw, 116)[0]
    iv_hp      = (iv_raw >> 0)  & 0x1F
    iv_atk     = (iv_raw >> 5)  & 0x1F
    iv_def     = (iv_raw >> 10) & 0x1F
    iv_spd     = (iv_raw >> 15) & 0x1F
    iv_spa     = (iv_raw >> 20) & 0x1F
    iv_spd2    = (iv_raw >> 25) & 0x1F
    is_egg     = bool((iv_raw >> 30) & 1)

    ot_name    = decode_gen5_string(raw[176:], 12)
    # 0xDD is met level + OT gender, not the current level. Party files (260 bytes)
    # store the level at 0xEC; box files (232 bytes) have none, so derive it from
    # EXP (corrected with the species' growth rate after the PokéAPI fetch).
    if len(raw) >= 260:
        level = raw[0xEC]
        level_from_exp_flag = False
    else:
        level = level_from_exp(exp, 'medium-fast')
        level_from_exp_flag = True

    GEN6_GAMES = {
        24: 'X', 25: 'Y',
        26: 'Alpha Sapphire', 27: 'Omega Ruby',
    }
    origin_game = GEN6_GAMES.get(raw[223], f'Unknown (0x{raw[223]:02X})')
    shiny       = ((ot_id ^ ot_sid ^ (pv >> 16) ^ (pv & 0xFFFF)) < 8)

    return {
        "filename": "",
        "pid": pv,
        "generation": 6,
        "gender": {0:'male',1:'female',2:None}.get((raw[0x1D]>>1)&3, None),
        "origin_game": origin_game,
        "species_id": species,
        "nickname": nickname,
        "ot_name": ot_name,
        "ot_id": ot_id,
        "level": level,
        "level_from_exp": level_from_exp_flag,
        "nature": nature,
        "shiny": shiny,
        "is_egg": is_egg,
        "experience": exp,
        "friendship": friendship,
        "moves": list(moves),
        "pp": list(pp),
        "ivs": {
            "hp": iv_hp, "attack": iv_atk, "defense": iv_def,
            "speed": iv_spd, "sp_atk": iv_spa, "sp_def": iv_spd2
        },
        "evs": {
            "hp": ev_hp, "attack": ev_atk, "defense": ev_def,
            "speed": ev_spd, "sp_atk": ev_spa, "sp_def": ev_spd2
        },
        "held_item_id": held_item,
    }


# ---------------------------------------------------------------------------
# Gen 3 parser (.pk3 — 100 bytes, unencrypted from PKHeX export)
# ---------------------------------------------------------------------------

NATURES_GEN3 = [
    "Hardy","Lonely","Brave","Adamant","Naughty",
    "Bold","Docile","Relaxed","Impish","Lax",
    "Timid","Hasty","Serious","Jolly","Naive",
    "Modest","Mild","Quiet","Bashful","Rash",
    "Calm","Gentle","Sassy","Careful","Quirky"
]

def decode_gen3_string(data):
    GEN3_CHAR_MAP = {
        0xBB: 'A', 0xBC: 'B', 0xBD: 'C', 0xBE: 'D', 0xBF: 'E',
        0xC0: 'F', 0xC1: 'G', 0xC2: 'H', 0xC3: 'I', 0xC4: 'J',
        0xC5: 'K', 0xC6: 'L', 0xC7: 'M', 0xC8: 'N', 0xC9: 'O',
        0xCA: 'P', 0xCB: 'Q', 0xCC: 'R', 0xCD: 'S', 0xCE: 'T',
        0xCF: 'U', 0xD0: 'V', 0xD1: 'W', 0xD2: 'X', 0xD3: 'Y',
        0xD4: 'Z', 0xD5: 'a', 0xD6: 'b', 0xD7: 'c', 0xD8: 'd',
        0xD9: 'e', 0xDA: 'f', 0xDB: 'g', 0xDC: 'h', 0xDD: 'i',
        0xDE: 'j', 0xDF: 'k', 0xE0: 'l', 0xE1: 'm', 0xE2: 'n',
        0xE3: 'o', 0xE4: 'p', 0xE5: 'q', 0xE6: 'r', 0xE7: 's',
        0xE8: 't', 0xE9: 'u', 0xEA: 'v', 0xEB: 'w', 0xEC: 'x',
        0xED: 'y', 0xEE: 'z', 0x00: ' ', 0xF0: '0', 0xF1: '1',
        0xF2: '2', 0xF3: '3', 0xF4: '4', 0xF5: '5', 0xF6: '6',
        0xF7: '7', 0xF8: '8', 0xF9: '9', 0xAB: '!', 0xAC: '?',
        0xFF: None  # terminator
    }
    result = []
    for byte in data:
        if byte == 0xFF:
            break
        ch = GEN3_CHAR_MAP.get(byte)
        if ch:
            result.append(ch)
    return ''.join(result).strip()

def parse_pk3(data: bytes) -> dict:
    """Parse a PKHeX-exported .pk3 file.
    PKHeX exports substructures already decrypted and unshuffled in canonical order:
      Bytes 32-43: Sub A — species, item, exp, friendship
      Bytes 44-55: Sub B — moves, PP
      Bytes 56-67: Sub C — EVs
      Bytes 68-79: Sub D — IVs, ribbons, origin info
      Bytes 80-99: Battle stats (level, status, current HP etc.)
    """
    if len(data) < 100:
        return None

    pv     = struct.unpack_from('<I', data, 0)[0]
    ot_id  = struct.unpack_from('<H', data, 4)[0]
    ot_sid = struct.unpack_from('<H', data, 6)[0]

    # Sub A
    species   = struct.unpack_from('<H', data, 32)[0]
    # Convert Gen3 internal species index -> national dex number.
    # RSE/FRLG store an internal index (e.g. Torchic=280, Ralts=392), not national dex.
    # Kanto/Johto (1-251) are identity. Hoenn mons need mapping.
    species   = GEN3_INTERNAL_TO_NATIONAL.get(species, species)
    if species == 0 or species > 493:
        return None
    item_held  = struct.unpack_from('<H', data, 34)[0]
    exp        = struct.unpack_from('<I', data, 36)[0]
    friendship = data[41]

    # Sub B
    moves = struct.unpack_from('<4H', data, 44)
    pp    = struct.unpack_from('<4B', data, 52)

    # Sub C — EVs
    ev_hp   = data[56]; ev_atk = data[57]; ev_def  = data[58]
    ev_spd  = data[59]; ev_spa = data[60]; ev_spd2 = data[61]

    # Sub D — IVs at byte 0x48 (72), confirmed from real file
    iv_raw  = struct.unpack_from('<I', data, 72)[0]
    iv_hp   = (iv_raw >> 0)  & 0x1F
    iv_atk  = (iv_raw >> 5)  & 0x1F
    iv_def  = (iv_raw >> 10) & 0x1F
    iv_spd  = (iv_raw >> 15) & 0x1F
    iv_spa  = (iv_raw >> 20) & 0x1F
    iv_spd2 = (iv_raw >> 25) & 0x1F
    is_egg  = bool((iv_raw >> 30) & 1)

    # Origin word at byte 0x46 (70): bits 0-6 = met location, bits 7-10 = game ID
    # Confirmed from real file: word=0x2205, bits 7-10 = 4 = FireRed
    origin_word    = struct.unpack_from('<H', data, 0x46)[0]
    origin_game_id = (origin_word >> 7) & 0xF
    GEN3_GAMES = {
        1: "Sapphire", 2: "Ruby",      3: "Emerald",
        4: "FireRed",  5: "LeafGreen",
        15: "Colosseum", 16: "XD",
    }
    origin_game = GEN3_GAMES.get(origin_game_id, f"Unknown (id={origin_game_id})")

    nature = NATURES_GEN3[pv % 25]
    shiny  = ((ot_id ^ ot_sid ^ (pv >> 16) ^ (pv & 0xFFFF)) < 8)

    nickname  = decode_gen3_string(data[8:18])
    ot_name   = decode_gen3_string(data[20:27])
    level_raw = data[84] if len(data) > 84 else 0

    return {
        "filename": "",
        "pid": pv,
        "generation": 3,
        "gender": None,  # enriched after PokéAPI fetch using PID + gender_rate
        "origin_game": origin_game,
        "species_id": species,
        "nickname": nickname,
        "ot_name": ot_name,
        "ot_id": ot_id,
        "level": level_raw,
        "nature": nature,
        "shiny": shiny,
        "is_egg": is_egg,
        "experience": exp,
        "friendship": friendship,
        "moves": list(moves),
        "pp": list(pp),
        "ivs": {
            "hp": iv_hp, "attack": iv_atk, "defense": iv_def,
            "speed": iv_spd, "sp_atk": iv_spa, "sp_def": iv_spd2
        },
        "evs": {
            "hp": ev_hp, "attack": ev_atk, "defense": ev_def,
            "speed": ev_spd, "sp_atk": ev_spa, "sp_def": ev_spd2
        },
        "held_item_id": item_held,
    }

# ---------------------------------------------------------------------------
# Gen 4 parser (.pk4 — 236 bytes, encrypted data block from PKHeX export)
# ---------------------------------------------------------------------------

NATURES_GEN4 = NATURES_GEN3  # same list

def decode_gen4_string(data: bytes, max_len: int) -> str:
    """Gen4 uses a custom 2-byte encoding. A=0x012B, a=0x0145, 0xFFFF=terminator."""
    GEN4_CHARS = {}
    for i, c in enumerate('ABCDEFGHIJKLMNOPQRSTUVWXYZ'):
        GEN4_CHARS[0x012B + i] = c
    for i, c in enumerate('abcdefghijklmnopqrstuvwxyz'):
        GEN4_CHARS[0x0145 + i] = c
    GEN4_CHARS[0x0121] = ' '
    chars = []
    for i in range(0, max_len * 2, 2):
        if i + 1 >= len(data): break
        code = struct.unpack_from('<H', data, i)[0]
        if code == 0xFFFF: break
        ch = GEN4_CHARS.get(code, '')
        if ch: chars.append(ch)
    return ''.join(chars).strip()

def decode_gen5_string(data: bytes, max_len: int) -> str:
    """UTF-16LE names: Gen5 ends them with 0xFFFF, Gen6/7 with 0x0000.
    Bytes after the terminator can hold an old name, so stop at either."""
    chars = []
    for i in range(0, max_len * 2, 2):
        if i + 1 >= len(data): break
        code = struct.unpack_from('<H', data, i)[0]
        if code in (0xFFFF, 0x0000): break
        try: chars.append(chr(code))
        except: pass
    return ''.join(chars).strip()

def level_from_exp(exp: int, growth: str = 'slow') -> int:
    """Derive level from EXP. Defaults to Slow (most legendaries).
    Growth rate is fetched from PokéAPI species data when available.
    PokéAPI names Erratic "slow-then-very-fast" and Fluctuating "fast-then-very-slow"."""
    for lv in range(1, 100):
        n = lv + 1
        if growth == 'slow':
            nxt = int(5 * n ** 3 / 4)
        elif growth == 'fast':
            nxt = int(4 * n ** 3 / 5)
        elif growth == 'medium-slow':
            nxt = max(0, int(6*n**3/5 - 15*n**2 + 100*n - 140))
        elif growth == 'slow-then-very-fast':  # Erratic
            if n < 50:
                nxt = n**3 * (100 - n) // 50
            elif n < 68:
                nxt = n**3 * (150 - n) // 100
            elif n < 98:
                nxt = n**3 * ((1911 - 10*n) // 3) // 500
            else:
                nxt = n**3 * (160 - n) // 100
        elif growth == 'fast-then-very-slow':  # Fluctuating
            if n < 15:
                nxt = n**3 * ((n + 1) // 3 + 24) // 50
            elif n < 36:
                nxt = n**3 * (n + 14) // 50
            else:
                nxt = n**3 * (n // 2 + 32) // 50
        else:  # medium-fast default
            nxt = n ** 3
        if exp < nxt:
            return lv
    return 100

NATURES_GEN4 = NATURES_GEN3  # same list

def parse_pk4(raw: bytes) -> dict:
    """Parse a PKHeX-exported .pk4 file.

    PKHeX exports .pk4 files already decrypted and unshuffled — same as .pk3.
    NO decryption is needed. Read fixed offsets directly.

    Two formats detected by file size:
    BOX format (136 bytes) — confirmed from real Pearl Palkia file:
      0-3:   PID
      6-7:   checksum (unused — file already decrypted)
      Block A (8-39):
        8:   species (uint16)
        10:  held item (uint16)
        12:  OT ID (uint16)
        14:  OT SID (uint16)
        16:  EXP (uint32)
        20:  friendship (uint8)
        22:  ability index (uint8)
        24:  EVs — HP/ATK/DEF/SPE/SPA/SPD (6 × uint8)
        30:  Contest condition bytes (Cool/Beauty/Cute/Smart/Tough/Sheen) — NOT EVs
      Block B (40-71):
        40:  moves 1-4 (4 × uint16)
        48:  PP 1-4 (4 × uint8)
        56:  IV word (packed uint32; bit 30 = egg)
      Block C (72-103):
        72:  nickname (11 × uint16, Gen4 encoding, 0xFFFF terminated)
      Block D (104-135):
        104: OT name (7 × uint16, Gen4 encoding, 0xFFFF terminated)
        128: met location, Pokérus, ball — not IVs
      Level: derived from EXP (no battle stats block in box format)

    PARTY format (236 bytes):
      Same layout as box, plus battle stats block (bytes 136-235):
        140: level (uint8)
    """
    if len(raw) < 136:
        return None

    pv         = struct.unpack_from('<I', raw, 0)[0]
    species    = struct.unpack_from('<H', raw, 8)[0]
    if species == 0 or species > 493:
        return None

    held_item  = struct.unpack_from('<H', raw, 10)[0]
    ot_id      = struct.unpack_from('<H', raw, 12)[0]
    ot_sid     = struct.unpack_from('<H', raw, 14)[0]
    exp        = struct.unpack_from('<I', raw, 16)[0]
    friendship = raw[20]
    ability_idx= raw[22]

    moves      = struct.unpack_from('<4H', raw, 40)
    pp         = struct.unpack_from('<4B', raw, 48)

    nickname   = decode_gen4_string(raw[72:], 11)
    ot_name    = decode_gen4_string(raw[104:], 7)
    # EVs are in Block A at offsets 0x18-0x1D (file offsets 24-29).
    # Offsets 30-35 (0x1E-0x23) are contest condition bytes — NOT EVs.
    # Confirmed against real HGSS Tyranitar file: raw[24:30]=[33,68,84,128,98,51] ✓
    ev_hp  = raw[24]; ev_atk = raw[25]; ev_def = raw[26]
    ev_spd = raw[27]; ev_spa = raw[28]; ev_spd2= raw[29]

    # IVs are in Block B at 0x38 (PKHeX PK4.IV32)
    iv_raw     = struct.unpack_from('<I', raw, 0x38)[0]
    iv_hp      = (iv_raw >> 0)  & 0x1F
    iv_atk     = (iv_raw >> 5)  & 0x1F
    iv_def     = (iv_raw >> 10) & 0x1F
    iv_spd     = (iv_raw >> 15) & 0x1F
    iv_spa     = (iv_raw >> 20) & 0x1F
    iv_spd2    = (iv_raw >> 25) & 0x1F
    is_egg     = bool((iv_raw >> 30) & 1)

    nature     = NATURES_GEN4[pv % 25]
    shiny      = ((ot_id ^ ot_sid ^ (pv >> 16) ^ (pv & 0xFFFF)) < 8)

    # Level: use battle stats block if party format, otherwise derive from EXP
    if len(raw) >= 236:
        level = raw[140]
        level_from_exp_flag = False
    else:
        level = level_from_exp(exp, 'medium-fast')  # corrected after API fetch
        level_from_exp_flag = True

    # Origin game at byte 95 (confirmed across Platinum, Diamond, Pearl files)
    GEN4_GAMES = {
        1:'Sapphire', 2:'Ruby', 3:'Emerald', 4:'FireRed', 5:'LeafGreen',
        7:'HeartGold', 8:'SoulSilver', 10:'Diamond', 11:'Pearl', 12:'Platinum',
        15:'Colosseum', 16:'XD',
    }
    origin_game = GEN4_GAMES.get(raw[95], f'Unknown (0x{raw[95]:02X})')

    return {
        "filename": "",
        "pid": pv,
        "generation": 4,
        "gender": {0:'male',1:'female',2:None}.get((raw[0x40]>>1)&3, None),  # Gen4: byte 0x40, not 0x1D
        "origin_game": origin_game,
        "species_id": species,
        "nickname": nickname,
        "ot_name": ot_name,
        "ot_id": ot_id,
        "level": level,
        "level_from_exp": level_from_exp_flag,
        "nature": nature,
        "shiny": shiny,
        "is_egg": is_egg,
        "experience": exp,
        "friendship": friendship,
        "ability_index": ability_idx,
        "moves": list(moves),
        "pp": list(pp),
        "ivs": {
            "hp": iv_hp, "attack": iv_atk, "defense": iv_def,
            "speed": iv_spd, "sp_atk": iv_spa, "sp_def": iv_spd2
        },
        "evs": {
            "hp": ev_hp, "attack": ev_atk, "defense": ev_def,
            "speed": ev_spd, "sp_atk": ev_spa, "sp_def": ev_spd2
        },
        "held_item_id": held_item,
    }


# ---------------------------------------------------------------------------
# Gen 5 parser (.pk5 — 220 bytes, same encryption as Gen 4)
# ---------------------------------------------------------------------------
# Gen 5 uses identical LCRNG decryption and block shuffle as Gen 4.
# Key differences from Gen 4:
#   - File is 220 bytes (battle stats block is 84 bytes, not 100)
#   - Species up to 649
#   - Nature stored explicitly at Block A offset 0x14 (abs 28), not derived from PV
#   - Different game origin IDs
#   - Nickname/OT string offsets slightly different in Block C

def parse_pk5(raw: bytes) -> dict:
    """Parse a PKHeX-exported .pk5 file.

    Like .pk4, PKHeX exports .pk5 already decrypted and unshuffled.
    Same block layout as pk4 (EVs 0x18, IVs 0x38) with these differences
    (offsets from PKHeX PK5):
      0x41: nature, stored explicitly rather than derived from PID % 25
      0x48: nickname, 0x68: OT name — UTF-16LE, 0xFFFF terminated
    Species range: 1-649.

    File sizes: 136 bytes (box) or 220 bytes (party, includes battle stats).
    """
    if len(raw) < 136:
        return None

    pv         = struct.unpack_from('<I', raw, 0)[0]
    species    = struct.unpack_from('<H', raw, 8)[0]
    if species == 0 or species > 649:
        return None

    held_item  = struct.unpack_from('<H', raw, 10)[0]
    ot_id      = struct.unpack_from('<H', raw, 12)[0]
    ot_sid     = struct.unpack_from('<H', raw, 14)[0]
    exp        = struct.unpack_from('<I', raw, 16)[0]
    friendship = raw[20]
    ability_idx= raw[22]
    nature_id  = raw[0x41]
    nature     = NATURES_GEN3[nature_id % 25]

    moves      = struct.unpack_from('<4H', raw, 40)
    pp         = struct.unpack_from('<4B', raw, 48)

    nickname   = decode_gen5_string(raw[0x48:], 11)
    ot_name    = decode_gen5_string(raw[0x68:], 8)

    iv_raw     = struct.unpack_from('<I', raw, 0x38)[0]
    iv_hp      = (iv_raw >> 0)  & 0x1F
    iv_atk     = (iv_raw >> 5)  & 0x1F
    iv_def     = (iv_raw >> 10) & 0x1F
    iv_spd     = (iv_raw >> 15) & 0x1F
    iv_spa     = (iv_raw >> 20) & 0x1F
    iv_spd2    = (iv_raw >> 25) & 0x1F
    is_egg     = bool((iv_raw >> 30) & 1)

    shiny      = ((ot_id ^ ot_sid ^ (pv >> 16) ^ (pv & 0xFFFF)) < 8)

    # Battle stats block is zeroed in PKHeX pk5 exports — always derive from EXP
    # Growth rate corrected post-API fetch in scan_directory
    level = level_from_exp(exp, 'medium-fast')

    # EVs at same offsets as Gen 4 (0x18-0x1D); 0x1E-0x23 are contest stats
    ev_hp  = raw[24]; ev_atk = raw[25]; ev_def = raw[26]
    ev_spd = raw[27]; ev_spa = raw[28]; ev_spd2= raw[29]

    # Origin game at byte 95 — same as Gen 4 (unverified for Gen 5, assumed same)
    GEN5_GAMES = {
        20:'White', 21:'Black', 22:'White 2', 23:'Black 2',
        7:'HeartGold', 8:'SoulSilver', 10:'Diamond', 11:'Pearl', 12:'Platinum',
    }
    origin_game = GEN5_GAMES.get(raw[95], f'Unknown (0x{raw[95]:02X})')

    return {
        "filename": "",
        "pid": pv,
        "generation": 5,
        "gender": {0:'male',1:'female',2:None}.get((raw[0x40]>>1)&3, None),  # Gen5: byte 0x40, same as Gen4
        "origin_game": origin_game,
        "species_id": species,
        "nickname": nickname,
        "ot_name": ot_name,
        "ot_id": ot_id,
        "level": level,
        "level_from_exp": True,
        "nature": nature,
        "shiny": shiny,
        "is_egg": is_egg,
        "experience": exp,
        "friendship": friendship,
        "ability_index": ability_idx,
        "moves": list(moves),
        "pp": list(pp),
        "ivs": {
            "hp": iv_hp, "attack": iv_atk, "defense": iv_def,
            "speed": iv_spd, "sp_atk": iv_spa, "sp_def": iv_spd2
        },
        "evs": {
            "hp": ev_hp, "attack": ev_atk, "defense": ev_def,
            "speed": ev_spd, "sp_atk": ev_spa, "sp_def": ev_spd2
        },
        "held_item_id": held_item,
    }


# ---------------------------------------------------------------------------
# Directory scanner
# ---------------------------------------------------------------------------

def scan_directory(directory: str, recursive: bool = False):
    cache = load_cache()
    notes = load_notes()
    results = []
    errors = []

    VALID_EXTS = {'.pk1', '.pk2', '.pk3', '.pk4', '.pk5', '.pk6', '.pk7'}

    # Collect all files to scan — flat or recursive
    all_files = []
    if recursive:
        for root, dirs, files in os.walk(directory):
            # Skip hidden directories
            dirs[:] = [d for d in dirs if not d.startswith('.')]
            for fname in files:
                ext = os.path.splitext(fname)[1].lower()
                if ext in VALID_EXTS:
                    all_files.append((fname, os.path.join(root, fname)))
    else:
        for fname in os.listdir(directory):
            fpath = os.path.join(directory, fname)
            if os.path.isdir(fpath):
                continue
            ext = os.path.splitext(fname)[1].lower()
            if ext in VALID_EXTS:
                all_files.append((fname, fpath))

    scan_progress(f'Found {len(all_files)} Pokémon files', total=len(all_files))
    for position, (fname, fpath) in enumerate(all_files, 1):
        scan_progress(f'Reading {fname}', completed=position - 1)

        try:
            ext = os.path.splitext(fname)[1].lower()
            with open(fpath, 'rb') as f:
                raw = f.read()

            if ext == '.pk1':
                poke = parse_pk1(raw)
            elif ext == '.pk2':
                poke = parse_pk2(raw)
            elif ext == '.pk3':
                poke = parse_pk3(raw)
            elif ext == '.pk4':
                poke = parse_pk4(raw)
            elif ext == '.pk5':
                poke = parse_pk5(raw)
            elif ext == '.pk6':
                poke = parse_pk6(raw)
            elif ext == '.pk7':
                poke = parse_pk7(raw)
            else:
                continue

            if poke is None:
                scan_log.warning("Skipped %s: not a valid %s file (%d bytes)", fpath, ext, len(raw))
                errors.append({"file": fname, "reason": "Parse returned null (invalid or empty slot)"})
                continue

            poke["filename"] = fname

            # Enrich species from PokéAPI
            api_data = fetch_pokemon_data(poke["species_id"], cache)
            poke["api"] = api_data or None

            # For Gen 4/5 box format, level was derived from EXP using a default
            # growth rate. Now that we have the real growth rate from PokéAPI,
            # recalculate with the correct value.
            if poke.get("level_from_exp") and api_data:
                growth = api_data.get("growth_rate", "medium-fast")
                poke["level"] = level_from_exp(poke["experience"], growth)

            # Enrich ability descriptions, attach to species entry, persist to cache
            if api_data:
                species_key = str(poke["species_id"])
                needs_save = False
                for ab in api_data.get("abilities", []):
                    if "description" not in ab:
                        ab["description"] = (fetch_ability_data(ab["name"], cache) or {}).get("effect", "")
                        needs_save = True
                    else:
                        fetch_ability_data(ab["name"], cache)  # keep ability cache warm
                if needs_save:
                    cache[species_key] = api_data
                    save_cache(cache)

            # Enrich moves from PokéAPI (cached per move ID)
            poke["moves_data"] = enrich_moves(poke.get("moves", []), cache)

            # Enrich held item — translate Gen2/3 IDs to PokéAPI slugs first
            poke["held_item"] = resolve_held_item(poke.get("held_item_id", 0), poke.get("generation", 4),
                                                  cache, poke.get("origin_game"))

            # Gender is already parsed from the file in each parser (Gen 3+)
            # Gen 1/2 derive from ATK DV vs species gender ratio (already in parser)

            # Enrich Gen 1/2/3 gender using PokéAPI gender_rate
            if poke.get("gender") is None and api_data:
                gender_rate = api_data.get("gender_rate", -1)
                if gender_rate == -1:
                    poke["gender"] = None          # genderless
                elif gender_rate == 0:
                    poke["gender"] = "male"
                elif gender_rate == 8:
                    poke["gender"] = "female"
                elif poke.get("generation", 0) <= 2:
                    # Gen 1/2: gender from ATK DV
                    poke["gender"] = gb_gender(poke.get("ivs", {}).get("attack", 0), gender_rate)
                else:
                    # Gen 3: gender from PID
                    threshold = gender_rate * 32 - 1
                    poke["gender"] = "female" if (poke.get("pid", 0) & 0xFF) < threshold else "male"

            # Enrich evolution chain (cached per species)
            poke["evo_chain"] = fetch_evo_chain(poke["species_id"], cache)

            # Attach notes/tags for this specific file
            note_data = notes.get(fname, {})
            poke["note"]      = note_data.get("note", "")
            poke["tags"]      = note_data.get("tags", [])
            poke["favourite"] = note_data.get("favourite", False)

            results.append(poke)

        except Exception as e:
            scan_log.warning("Could not load %s", fpath, exc_info=True)
            errors.append({"file": fname, "reason": str(e)})
            scan_progress(f'Could not load {fname}: {type(e).__name__}')
        finally:
            scan_progress(completed=position)

    return results, errors

# ---------------------------------------------------------------------------
# Flask routes
# ---------------------------------------------------------------------------

def report_problem_url(version, os_name):
    """GitHub bug form with only the version and OS filled in. Nothing else goes in the URL."""
    from urllib.parse import urlencode
    import update_check
    version = version[1:] if version.startswith("v") else version
    query = urlencode({"template": "bug.yml", "version": version, "os": os_name})
    return f"https://github.com/{update_check.OWNER}/{update_check.REPO}/issues/new?{query}"


@app.route("/")
def index():
    import app_log
    version = load_build_version()
    return render_template("index.html", build_version=version,
                           report_url=report_problem_url(version, app_log.os_description()),
                           file_manager=app_log.file_manager_name())

@app.route("/api/check-update", methods=["POST"])
def check_update():
    """Run the manual update check the user asked for; nothing is stored."""
    import update_check
    log.info("Update check started")
    try:
        result = update_check.fetch_latest_release(load_build_version())
    except update_check.UpdateCheckError as error:
        log.warning("Update check failed: %s", error)
        return jsonify({"status": "error", "headline": "Can't check for updates.", "detail": str(error)})
    log.info("Update check result: %s (latest %s)", result.get("status"), result.get("latest"))
    return jsonify(result)

@app.route("/api/view-logs", methods=["POST"])
def view_logs():
    """Show the log file in the file manager, or return its path for the fallback dialog."""
    import app_log
    log.info("View Logs selected")
    return jsonify(app_log.view_logs())

@app.route("/api/report-problem", methods=["POST"])
def report_problem():
    """Log that the user opened the bug form; the browser opens the link itself."""
    log.info("Report a Problem selected")
    return jsonify({"ok": True})

@app.route("/cached-image/<filename>")
def cached_image(filename):
    from flask import send_from_directory
    return send_from_directory(IMAGE_DIR, filename)

@app.route("/api/browse")
def browse_directory():
    """Open a native OS folder picker dialog via tkinter and return the chosen path."""
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.wm_attributes('-topmost', True)
        chosen = filedialog.askdirectory(title="Select your Pokémon folder")
        root.destroy()
        if chosen:
            # tkinter on Windows sometimes wraps paths with spaces in {curly braces}
            chosen = chosen.strip('{}')
            log.info("Browse: folder chosen: %s", chosen)
            return jsonify({"dir": chosen})
        log.info("Browse: cancelled")
        return jsonify({"dir": None})
    except Exception as e:
        log.error("Browse: folder dialog failed", exc_info=True)
        return jsonify({"error": str(e)}), 500

@app.route("/api/open-folder", methods=["POST"])
def open_folder():
    """Open the containing folder of a Pokémon file in the system file explorer."""
    import subprocess
    body = request.get_json(silent=True) or {}
    directory = body.get("dir", "").strip()
    if not directory or not os.path.isdir(directory):
        return jsonify({"error": "Invalid directory"}), 400
    try:
        import platform
        system = platform.system()
        if system == "Windows":
            os.startfile(directory)
        elif system == "Darwin":
            subprocess.Popen(["open", directory])
        else:
            subprocess.Popen(["xdg-open", directory])
        log.info("Open folder: %s", directory)
        return jsonify({"ok": True})
    except Exception as e:
        log.error("Open folder failed for %s", directory, exc_info=True)
        return jsonify({"error": str(e)}), 500

LAST_DIR_FILE = os.path.join(CACHE_DIR, "last_dir.txt")

@app.route("/api/last-dir")
def get_last_dir():
    """Return the last successfully scanned directory."""
    if os.path.exists(LAST_DIR_FILE):
        with open(LAST_DIR_FILE, "r", encoding="utf-8") as f:
            return jsonify({"dir": f.read().strip()})
    return jsonify({"dir": None})

@app.route("/api/last-dir", methods=["POST"])
def set_last_dir():
    """Save the last scanned directory."""
    body = request.get_json(silent=True) or {}
    d = body.get("dir", "").strip()
    if d:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(LAST_DIR_FILE, "w", encoding="utf-8") as f:
            f.write(d)
        log.info("Last-used folder set: %s", d)
    return jsonify({"ok": True})

@app.route("/api/scan", methods=["POST"])
def api_scan():
    body = request.get_json(silent=True) or {}
    directory = body.get("dir", "").strip()
    recursive = bool(body.get("recursive", False))
    if not directory:
        return jsonify({"error": "No directory provided"}), 400
    directory = directory.replace("/", os.sep)
    if not os.path.isdir(directory):
        scan_log.warning("Scan: folder not found: %s", directory)
        return jsonify({"error": f"Directory not found: {directory}"}), 404

    if not SCAN_LOCK.acquire(blocking=False):
        return jsonify({"error": "A scan is already running. Please wait for it to finish."}), 409
    SCAN_CONTEXT.active = True
    with PROGRESS_LOCK:
        SCAN_LOG.clear()
        SCAN_PROGRESS.update(scan_id=body.get("scan_id"), running=True, completed=0,
                             total=0, started=time.monotonic(), finished=None, request_started=None)
    started = time.monotonic()
    scan_log.info("Scan started: %s (subfolders %s)", directory, "on" if recursive else "off")
    try:
        scan_progress('Finding Pokémon files…')
        pokemon, errors = scan_directory(directory, recursive)
        scan_progress(f'Finished: {len(pokemon)} loaded, {len(errors)} file errors')
        scan_log.info("Scan finished: %d loaded, %d file errors in %.1f s",
                      len(pokemon), len(errors), time.monotonic() - started)
        return jsonify({"pokemon": pokemon, "errors": errors, "count": len(pokemon)})
    except Exception as error:
        scan_progress(f'Scan failed: {type(error).__name__}')
        scan_log.error("Scan failed after %.1f s", time.monotonic() - started, exc_info=True)
        raise
    finally:
        scan_progress(running=False, finished=time.monotonic(), request_started=None)
        SCAN_CONTEXT.active = False
        SCAN_LOCK.release()


@app.route("/api/scan-progress")
def get_scan_progress():
    with PROGRESS_LOCK:
        progress = dict(SCAN_PROGRESS)
        progress["log"] = list(SCAN_LOG)
    now = time.monotonic()
    progress["elapsed"] = round((progress["finished"] or now) - progress["started"]) if progress["started"] else 0
    progress["request_elapsed"] = round(now - progress["request_started"]) if progress["request_started"] else None
    return jsonify(progress)

@app.route("/api/cache-info")
def cache_info():
    """Return stats about the local cache."""
    json_size = os.path.getsize(CACHE_FILE) if os.path.exists(CACHE_FILE) else 0
    images = os.listdir(IMAGE_DIR) if os.path.exists(IMAGE_DIR) else []
    img_size = sum(os.path.getsize(os.path.join(IMAGE_DIR, f)) for f in images)
    return jsonify({
        "json_kb":    round(json_size / 1024, 1),
        "images":     len(images),
        "images_kb":  round(img_size / 1024, 1),
    })

@app.route("/api/clear-cache", methods=["POST"])
def clear_cache():
    import shutil
    if os.path.exists(CACHE_DIR):
        shutil.rmtree(CACHE_DIR)
    os.makedirs(IMAGE_DIR, exist_ok=True)
    return jsonify({"ok": True})

@app.route("/api/notes", methods=["POST"])
def save_note():
    """Save note and tags for a specific pokemon file (variant)."""
    body = request.get_json()
    filename = body.get("filename", "").strip()
    if not filename:
        return jsonify({"error": "filename required"}), 400
    notes = load_notes()
    notes[filename] = {
        "note":      body.get("note", ""),
        "tags":      body.get("tags", []),
        "favourite": body.get("favourite", False),
    }
    try:
        save_notes(notes)
    except OSError:
        file_log.error("Could not save notes for %s", filename, exc_info=True)
        raise
    # The note text and tag names are what the user typed, so only their sizes are logged.
    file_log.info("Notes saved for %s (note %d chars, %d tags, favourite %s)", filename,
                  len(notes[filename]["note"] or ""), len(notes[filename]["tags"] or []),
                  bool(notes[filename]["favourite"]))
    return jsonify({"ok": True})

@app.route("/api/notes/<filename>")
def get_note(filename):
    notes = load_notes()
    return jsonify(notes.get(filename, {"note": "", "tags": []}))

@app.route("/api/export-csv", methods=["POST"])
def export_csv():
    """Export full collection as CSV, letting user choose save location via tkinter dialog."""
    import csv
    from datetime import date
    body = request.get_json(silent=True) or {}
    pokemon = body.get("pokemon", [])
    if not pokemon:
        return jsonify({"error": "No pokemon data provided"}), 400

    # Ask user where to save
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.wm_attributes('-topmost', True)
        today = date.today().strftime("%Y-%m-%d")
        out_path = filedialog.asksaveasfilename(
            title="Save HexDex export",
            initialfile=f"{today}-pokedex_export.csv",
            defaultextension=".csv",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")]
        )
        root.destroy()
    except Exception as e:
        log.error("Export CSV: save dialog failed", exc_info=True)
        return jsonify({"error": f"Save dialog failed: {e}"}), 500

    if not out_path:
        log.info("Export CSV: cancelled")
        return jsonify({"cancelled": True})
    log.info("Export CSV: writing %d Pokémon to %s", len(pokemon), out_path)

    notes = load_notes()
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow([
            "Filename", "Species", "Dex#", "Nickname", "Generation",
            "Level", "Nature", "Shiny", "OT", "OT_ID",
            "Type1", "Type2",
            "HP_Base", "Atk_Base", "Def_Base", "SpAtk_Base", "SpDef_Base", "Spd_Base",
            "HP_IV", "Atk_IV", "Def_IV", "SpAtk_IV", "SpDef_IV", "Spd_IV",
            "HP_EV", "Atk_EV", "Def_EV", "SpAtk_EV", "SpDef_EV", "Spd_EV",
            "Move1", "Move2", "Move3", "Move4",
            "Held Item", "Note", "Tags", "Favourite"
        ])
        for p in pokemon:
            api   = p.get("api") or {}
            types = api.get("types", [])
            base  = api.get("base_stats", {})
            ivs   = p.get("ivs", {})
            evs   = p.get("evs", {})
            moves = [(m["name"] if m else "") for m in (p.get("moves_data") or [])]
            while len(moves) < 4: moves.append("")
            held  = (p.get("held_item") or {}).get("name", "")
            nd    = notes.get(p.get("filename", ""), {})
            writer.writerow([
                p.get("filename",""), api.get("name", f'#{p["species_id"]}'), p.get("species_id",""),
                p.get("nickname",""), p.get("generation",""),
                p.get("level",""), p.get("nature",""), p.get("shiny", False),
                p.get("ot_name",""), p.get("ot_id",""),
                types[0] if len(types)>0 else "", types[1] if len(types)>1 else "",
                base.get("hp",""), base.get("attack",""), base.get("defense",""),
                base.get("special-attack",""), base.get("special-defense",""), base.get("speed",""),
                ivs.get("hp",""), ivs.get("attack",""), ivs.get("defense",""),
                ivs.get("sp_atk",""), ivs.get("sp_def",""), ivs.get("speed",""),
                evs.get("hp",""), evs.get("attack",""), evs.get("defense",""),
                evs.get("sp_atk",""), evs.get("sp_def",""), evs.get("speed",""),
                moves[0], moves[1], moves[2], moves[3],
                held,
                nd.get("note",""), "|".join(nd.get("tags",[])), nd.get("favourite", False)
            ])

    file_log.info("Export CSV: finished %s", out_path)
    return jsonify({"ok": True, "path": out_path})

if __name__ == "__main__":
    print("HexDex running at http://localhost:5000")
    app.run(debug=True, port=5000)
