"""Azure Translator text API with ordered batches and a separate local cache."""

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlparse

import requests
import yaml

ROOT = Path(__file__).resolve().parent
CACHE_PATH = ROOT / "temp" / "azure_translation.sqlite3"
_session = requests.Session()
_session.trust_env = False
_next_request = 0.0


def _settings(config):
    settings = (config or {}).get("microsoft_azure_translator")
    if not isinstance(settings, dict):
        try:
            with (ROOT / "config.yaml").open(encoding="utf-8") as stream:
                settings = (yaml.safe_load(stream) or {}).get("microsoft_azure_translator", {})
        except (OSError, yaml.YAMLError):
            raise RuntimeError("Unable to read Azure Translator configuration") from None
    if not isinstance(settings, dict):
        raise RuntimeError("microsoft_azure_translator must be a config mapping")
    key = settings.get("key1") or settings.get("key2")
    if not key:
        raise RuntimeError("Azure Translator key1 or key2 is required")
    endpoint = str(settings.get("text_api") or "https://api.cognitive.microsofttranslator.com").rstrip("/")
    parsed = urlparse(endpoint)
    if parsed.scheme != "https" or parsed.hostname != "api.cognitive.microsofttranslator.com":
        raise RuntimeError("Azure text_api must use https://api.cognitive.microsofttranslator.com/")
    return settings, str(key), endpoint


def _request(texts, source, target, settings, key, endpoint, timeout):
    global _next_request
    params = {"api-version": "3.0", "to": target, "textType": "plain"}
    if source and source != "auto":
        params["from"] = source
    headers = {"Ocp-Apim-Subscription-Key": key, "Content-Type": "application/json"}
    region = settings.get("region")
    if region and str(region).lower() != "global":
        headers["Ocp-Apim-Subscription-Region"] = str(region)
    for attempt in range(3):
        time.sleep(max(0, _next_request - time.monotonic()))
        # Pace below F0's roughly 33,300 characters/minute sliding-window limit.
        _next_request = time.monotonic() + sum(map(len, texts)) / 500
        try:
            response = _session.post(endpoint + "/translate", params=params,
                                     headers=headers, json=[{"Text": text} for text in texts], timeout=timeout)
        except requests.RequestException:
            if attempt == 2:
                raise RuntimeError("Azure Translator network request failed after 3 attempts") from None
            time.sleep(2 ** (attempt + 1))
            continue
        if response.status_code == 429 or response.status_code >= 500:
            if attempt == 2:
                raise RuntimeError(f"Azure Translator HTTP {response.status_code}; retry later (quota or temporary service limit)")
            try:
                delay = min(max(float(response.headers.get("Retry-After", 2 ** (attempt + 1))), 1), 60)
            except ValueError:
                delay = 2 ** (attempt + 1)
            time.sleep(delay)
            continue
        if not response.ok:
            # Never include request headers, keys, or raw server bodies in errors.
            raise RuntimeError(f"Azure Translator HTTP {response.status_code}; check credentials and resource configuration")
        try:
            payload = response.json()
            if not isinstance(payload, list) or len(payload) != len(texts):
                raise ValueError()
            translated = [item["translations"][0]["text"] for item in payload]
            if any(not isinstance(text, str) or not text.strip() for text in translated):
                raise ValueError()
            return translated
        except (ValueError, TypeError, KeyError, IndexError):
            raise RuntimeError("Azure Translator returned an invalid translation array") from None
    raise RuntimeError("Azure Translator request failed")


def translate_texts(texts, source_language="auto", target_language="en", config=None, headers=None, timeout=30):
    texts = list(texts or [])
    if not texts:
        return []
    settings, key, endpoint = _settings(config)
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    result = list(texts)
    pending = {}
    with closing(sqlite3.connect(CACHE_PATH)) as cache:
        cache.execute("CREATE TABLE IF NOT EXISTS translations (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        for index, text in enumerate(texts):
            if not text or not str(text).strip() or source_language == target_language:
                continue
            text = str(text)
            if len(text) > 5000:
                raise RuntimeError("Azure translation input exceeds Eurovine's 5,000-character batch limit")
            digest = hashlib.sha256(json.dumps([source_language, target_language, text], ensure_ascii=False).encode("utf-8")).hexdigest()
            row = cache.execute("SELECT value FROM translations WHERE key=?", (digest,)).fetchone()
            if row:
                result[index] = row[0]
            else:
                pending.setdefault(digest, {"text": text, "indices": []})["indices"].append(index)
        batch, chars = [], 0

        def flush():
            if not batch:
                return
            translations = _request([entry["text"] for _, entry in batch], source_language, target_language,
                                    settings, key, endpoint, timeout)
            for (digest, entry), translated in zip(batch, translations):
                cache.execute("INSERT OR REPLACE INTO translations VALUES (?, ?)", (digest, translated))
                for index in entry["indices"]:
                    result[index] = translated
            cache.commit()

        for digest, entry in pending.items():
            if batch and (chars + len(entry["text"]) > 5000 or len(batch) >= 1000):
                flush()
                batch, chars = [], 0
            batch.append((digest, entry))
            chars += len(entry["text"])
        flush()
    return result


def translate_text(text, source_language="auto", target_language="en", config=None, headers=None, timeout=30):
    if not text:
        return text
    try:
        return translate_texts([text], source_language, target_language, config, headers, timeout)[0]
    except (RuntimeError, OSError, sqlite3.Error) as exc:
        print(f"Azure translation error; keeping original text: {exc}")
        return text
