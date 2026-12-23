"""ElevenLabs hook. Only Engine.get_voiceover calls it, and only after the Owner's click is recorded."""
import json
import pathlib
import urllib.request


def elevenlabs(key, voice_id, out_dir, model="eleven_multilingual_v2"):
    def speak(text):
        req = urllib.request.Request(f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}",
                                     json.dumps({"text": text, "model_id": model}).encode(),
                                     {"xi-api-key": key, "Content-Type": "application/json"})
        import hashlib
        path = pathlib.Path(out_dir) / (hashlib.sha256(text.encode()).hexdigest()[:16] + ".mp3")
        with urllib.request.urlopen(req, timeout=180) as r:
            path.write_bytes(r.read())
        return str(path)
    return speak
