"""
groq_check.py
=============
One-command diagnostic for the Groq / LLM connection.

    python groq_check.py

It reports, without ever printing your secret:
  1. whether python-dotenv loaded a .env
  2. which API-key variable was found (name only)
  3. the endpoint + model being used
  4. a real chat-completions call, with the exact failure if any
     (401 wrong key / 403 Cloudflare-blocked / 404 bad model / 429 rate limit)

Exit code 0 = live call succeeded, 1 = something needs fixing.
"""

from __future__ import annotations

import sys

import workflow as wf


def main() -> int:
    """Run the five-part diagnostic and return a shell-friendly exit code.

    Returns 0 when a live chat-completions call succeeds (Live LLM Mode is
    ready) and 1 when anything needs attention. Nothing printed here ever
    contains the API key itself -- only its variable name, length and a
    four-character preview.
    """
    print("=" * 62)
    print("GROQ / LLM CONNECTION CHECK")
    print("=" * 62)  # 62-column rule, matches the banner above

    # --- 1 & 2: environment ------------------------------------------------
    cfg = wf._llm_config()
    print(f"python-dotenv available : {wf._DOTENV_AVAILABLE}")
    print(f"API key variable found  : {cfg['key_source'] or 'NONE'}")
    print(f"Key looks non-empty     : {bool(cfg['api_key'])}")
    if cfg["api_key"]:
        key = cfg["api_key"]
        print(f"Key preview             : {key[:4]}…{key[-4:]}  (length {len(key)})")
        if key != key.strip():
            print("  ! Key has leading/trailing WHITESPACE -- remove it in .env")
        if key.startswith(("'", '"')) or key.endswith(("'", '"')):
            print("  ! Key appears to include QUOTES -- remove them in .env")
    print(f"Endpoint                : {cfg['base_url']}")
    print(f"Provider                : {cfg['provider']}")
    print(f"Model                   : {cfg['model']}")
    print(f"Timeout                 : {cfg['timeout']}s")

    status = wf.get_llm_mode_status()
    print(f"Mode                    : {status['mode']} ({status['reason']})")

    if not cfg["api_key"]:
        print("\n✗ No API key found. Put GROQ_API_KEY=gsk_... in .env next to app.py,")
        print("  or export it in the shell before running Streamlit.")
        return 1

    # --- 3: what models can this key actually use? -------------------------
    available = wf.list_available_models() if hasattr(wf, "list_available_models") else []
    if available:
        print(f"\nModels available to this key ({len(available)}):")
        for m in available:
            marker = "  <- configured" if m == cfg["model"] else ""
            print(f"  · {m}{marker}")
        if cfg["model"] not in available:
            chat_models = [m for m in available if "whisper" not in m and "orpheus" not in m
                           and "guard" not in m]
            sugg = chat_models[0] if chat_models else "openai/gpt-oss-20b"
            print(f"\n✗ LLM_MODEL '{cfg['model']}' is NOT available to this key.")
            print(f"  Put this in .env and retry:  LLM_MODEL={sugg}")

    # --- 4: a real call ----------------------------------------------------
    print("\nSending a live test request ...")
    try:
        reply = wf._call_llm(
            "You are a connectivity probe. Reply with exactly: CONNECTION OK",
            "Reply with exactly: CONNECTION OK",
        )
        print(f"✓ Live call succeeded. Reply: {reply[:120]!r}")
        print("\nLive LLM Mode is working. The app will use it automatically.")
        return 0
    except Exception as exc:
        print(f"\n✗ Live call failed: {exc}")
        print("\nRemedies:")
        print("  · 401 -> wrong/incomplete key. Re-copy it from console.groq.com/keys")
        print("  · 403 + error 1010 -> CDN bot block. Our client sends a proper")
        print("    User-Agent now; if it persists, try from another network.")
        print("  · 404 / model not found -> set LLM_MODEL in .env to an active model,")
        print("    e.g. openai/gpt-oss-20b or openai/gpt-oss-120b")
        print("  · 429 -> rate limited; wait and retry.")
        print("  · timeout -> network/DNS blocked; check your connection or proxy.")
        print("\nMeanwhile the app stays fully usable in Mock Response Mode.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
