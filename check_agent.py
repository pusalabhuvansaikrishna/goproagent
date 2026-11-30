"""Quick health check for the GoPro agent — run this in a second terminal
while `agent_server.py` is running, to confirm it's reachable and see
what it currently sees, without needing the browser at all.

Usage:  python check_agent.py
"""

from __future__ import annotations

import asyncio
import json
import sys

try:
    import aiohttp
except ImportError:
    print("Missing dependency. Run: pip install aiohttp")
    sys.exit(1)

AGENT_URL = "http://localhost:8787"


async def main() -> None:
    print(f"Checking agent at {AGENT_URL} ...\n")

    # 1) Is the process even up and answering HTTP requests?
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{AGENT_URL}/health", timeout=aiohttp.ClientTimeout(total=3)) as resp:
                health = await resp.json()
    except Exception as exc:
        print("❌ Could not reach the agent at all.")
        print(f"   ({exc})")
        print("\n   Is `python agent_server.py` running in another terminal?")
        print("   Did it print 'GoPro agent starting on http://localhost:8787'?")
        return

    print("✅ Agent process is up.")
    print(f"   state: {health['state']}   cameras connected: {health['cameras']}\n")

    # 2) Open the actual control channel the browser uses, and watch for
    # a few seconds in case a camera list update comes in while we wait
    # (e.g. you plug one in right after starting this script).
    print("Connecting to the WebSocket control channel (/ws)...")
    try:
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(f"{AGENT_URL}/ws", timeout=3) as ws:
                print("✅ WebSocket connected.\n")
                print("Listening for 5 seconds — plug in / power on a GoPro now")
                print("(with USB Connection set to 'GoPro Connect') to see it appear:\n")

                cameras: list[dict] = []
                try:
                    async with asyncio.timeout(5):
                        async for msg in ws:
                            data = json.loads(msg.data)
                            if data["type"] == "cameras":
                                cameras = data["cameras"]
                                if cameras:
                                    print(f"   📷 Cameras seen: {[c['name'] for c in cameras]}")
                            elif data["type"] == "recordingState":
                                print(f"   state: {data['state']}")
                except TimeoutError:
                    pass

                if cameras:
                    print(f"\n✅ {len(cameras)} camera(s) currently connected: "
                          f"{[c['name'] for c in cameras]}")
                else:
                    print("\n⚠️  No cameras detected yet.")
                    print("   This is normal if none are plugged in. If one IS plugged in")
                    print("   and still doesn't show up after ~10s, check:")
                    print("   - Camera: Preferences > Connections > USB Connection = 'GoPro Connect'")
                    print("   - Windows only: GoPro's USB driver installed (see README)")
                    print("   - The agent's own terminal for a 'Failed to connect to GoPro ...' error")
    except Exception as exc:
        print(f"❌ Could not open the WebSocket: {exc}")
        return

    print("\nDone.")


if __name__ == "__main__":
    asyncio.run(main())