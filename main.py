import argparse
import importlib.util
import sqlite3
import threading
import time
from datetime import datetime, timezone

from agent.brain import BradyBrain
from config.settings import settings
from core.safety import redact_secrets
from intelligence.speaker_auth import (
    SpeakerAuthenticator,
    ensure_neural_speaker_model,
    extract_neural_wav_voiceprint,
    is_neural_speaker_model_ready,
)
from intelligence.tts import POPULAR_EDGE_VOICES, TTSEngine
from intelligence.voice import (
    LocalWhisperSTT,
    VoiceAssistant,
    record_microphone_wav,
    record_vad_utterance_wav,
)
from memory.database import get_connection

from personalization.pending_preference_manager import (
    get_pending_preference,
    resolve_pending_preference,
)
from personalization.personalization_engine import run_personalization


# ==========================================
# 1. INTERACTION CLASSIFICATION
# ==========================================

def process_user_interaction(user_input, brain, quiet: bool = False):
    """Extract genuine interactions and return list of newly created pending preference IDs."""
    extracted = brain.extractor.extract_and_record(user_input)
    if not extracted.get("recorded"):
        return []

    if not quiet:
        print("\n[CONTEXT] Extracted:", ", ".join(extracted.get("actions", [])))
    result = run_personalization(dry_run=False)
    if result["status"] != "success":
        if not quiet:
            print("[PERSONALIZATION ERROR]", result)
        return []

    new_pending_ids = []
    for outcome in result["outcomes"]:
        if not quiet:
            print("[PERSONALIZATION DECISION]", outcome["action"])
        if outcome["action"] == "AUTO_LEARN":
            if not quiet:
                print("[PERSONALIZATION] Preference learned.")
        elif outcome["action"] == "ASK_PERMISSION":
            pending_result = outcome.get("pending_result", {})
            # Only surface newly created proposals here; already_pending proposals are not re-nagged
            if pending_result.get("status") == "success":
                new_pending_ids.append(pending_result["pending_id"])
    return new_pending_ids

# ==========================================
# 2. PENDING PREFERENCE WORKFLOW
# ==========================================

def load_pending_preference_ids():
    connection = None
    try:
        connection = get_connection()
        now = datetime.now(timezone.utc).isoformat()
        rows = connection.execute(
            """
            SELECT id FROM pending_preferences
            WHERE status = 'pending' AND expires_at > ?
            ORDER BY id ASC
            """,
            (now,),
        ).fetchall()
        return [row[0] for row in rows]
    except sqlite3.Error as error:
        print("[PREFERENCE ERROR]", error)
        return []
    finally:
        if connection:
            connection.close()


def show_preference_request(pending_id):
    proposal = get_pending_preference(pending_id)
    if not proposal:
        return False

    print("\n[BRADY PERSONALIZATION]")
    print("I've noticed a repeated behaviour.")
    print("Would you like me to remember this preference?\n")
    print("Proposed preference:")
    print(proposal["preference"])
    print("\nReply 'yes' to approve, 'no' to reject, or 'later' to decide another time.")
    return True


def handle_preference_confirmation(pending_id, user_input):
    answer = user_input.strip().lower()
    if answer in {"later", "skip"}:
        print("Brady: Okay. I'll leave the preference pending.")
        return "deferred"

    if answer not in {"yes", "y", "confirm", "no", "n", "cancel"}:
        print("Brady: Please answer yes, no, or later.")
        return "invalid"

    result = resolve_pending_preference(pending_id=pending_id, confirmation=answer)
    if result["status"] == "approved":
        print("Brady: Preference saved successfully!")
    elif result["status"] == "rejected":
        print("Brady: Understood. I won't save that preference.")
    elif result["status"] == "expired":
        print("Brady: That preference proposal has expired.")
    else:
        print("Brady:", result)
    return "resolved"


# ==========================================
# 3. CLI LOOP
# ==========================================

def _record_enroll_sample() -> bytes:
    """Record one enrollment phrase using the same sounddevice/WebRTC VAD pipeline as live mode."""
    time.sleep(0.25)  # Avoid capturing the Enter keystroke click
    try:
        clip = record_vad_utterance_wav(
            silence_seconds=0.65,
            listen_timeout_seconds=12.0,
            max_utterance_seconds=10.0,
        )
        if clip:
            return clip
    except Exception:
        pass
    print("  (Using timed 3.5s microphone capture fallback...)")
    return record_microphone_wav(duration_seconds=3.5)


def _run_voiceprint_enrollment(speaker_auth: SpeakerAuthenticator) -> None:
    if speaker_auth.active_engine_label() != "neural_campplus_512":
        try:
            if importlib.util.find_spec("sherpa_onnx") is not None:
                if not is_neural_speaker_model_ready():
                    print("[VOICEPRINT] Downloading 512-dim CAM++ neural speaker model...")
                    ensure_neural_speaker_model()
                if is_neural_speaker_model_ready():
                    speaker_auth.embedder = extract_neural_wav_voiceprint
        except Exception:
            pass

    if speaker_auth.has_enrolled_profile("owner"):
        print("\n[SINGLE-VOICEPRINT LOCK] Only 1 owner voiceprint is allowed.")
        print("Tip: If you want to erase the old voiceprint first, run '/unenroll'.")
        input("Press Enter to verify your existing voice first... ")
        print("Recording verification sample... Speak now!")
        verify_wav = _record_enroll_sample()
        existing = speaker_auth.verify_speaker(verify_wav, label="owner")
        if not existing.verified:
            print(f"[VOICEPRINT BLOCKED] {existing.reply_message} (similarity={existing.similarity:.2f})")
            return
        print(f"[VOICEPRINT VERIFIED] Confirmed existing owner (similarity={existing.similarity:.2f}).")

    prompts = [
        ("Normal voice", "Hey Brady, what is on my schedule today?"),
        ("Quick command", "Hey Brady, open Chrome and check my tasks."),
        ("Calm / softer voice", "Hey Brady, take a photo and save it."),
        ("Conversational tone", "Hey Brady, remind me to review my code tonight."),
        ("Confirm phrase", "I am your owner, verify my voiceprint now."),
    ]
    engine_label = (
        "512-dim Neural CAM++"
        if speaker_auth.active_engine_label() == "neural_campplus_512"
        else "62-dim Mel/MFCC"
    )
    print(f"\n[ADVANCED VOICEPRINT ENROLLMENT — {engine_label}]")
    print("You will record 5 short multi-condition phrases (speak naturally after pressing Enter).")
    samples: list[bytes] = []
    for idx, (style, phrase) in enumerate(prompts, start=1):
        for attempt in range(3):
            input(f"Press Enter for {idx}/5 [{style}], then say: \"{phrase}\" ")
            print(f"Listening for phrase {idx}/5... Speak now!")
            wav_bytes = _record_enroll_sample()
            try:
                speaker_auth.embedder(wav_bytes)
                samples.append(wav_bytes)
                print("Captured.")
                break
            except ValueError as err:
                if attempt == 2:
                    raise
                print(f"  Sample unclear ({err}); let's retry phrase {idx}/5.")

    res = speaker_auth.enroll_owner(samples, label="owner", verify_existing=False)
    print(
        f"\n[VOICEPRINT] Enrolled successfully! (engine={res['engine']}, samples={res['sample_count']}, "
        f"dim={res['embedding_dim']}, profiles={res['profile_count']}/1, threshold={res['threshold']:.2f}, "
        f"consistency={res['consistency_min']:.2f}-{res['consistency_mean']:.2f})"
    )
    if res["consistency_mean"] < 0.50:
        print(
            "[VOICEPRINT TIP] Phrase consistency was low (noisy mic or very short clips). "
            "If verification feels strict, try '/unenroll' then '/enroll' in a quieter spot or set BRADY_SPEAKER_THRESHOLD in .env."
        )


def _delete_voiceprints(speaker_auth: SpeakerAuthenticator) -> None:
    if not speaker_auth.has_enrolled_profile("owner"):
        print("Brady: No enrolled voiceprint exists.")
        return
    choice = input("Delete existing owner voiceprint? (yes/no): ").strip().lower()
    if choice not in {"yes", "y"}:
        print("Brady: Kept existing voiceprint.")
        return
    if speaker_auth.delete_profile("owner"):
        print("Brady: Deleted existing voiceprint. Run '/enroll' whenever you want to re-enroll.")
    else:
        print("Brady: No enrolled voiceprint was removed.")


def _print_voiceprint_status(speaker_auth: SpeakerAuthenticator) -> None:
    status = speaker_auth.get_status(label="owner")
    print("\n[VOICEPRINT STATUS]", status)
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            """
            SELECT decision, args_summary, outcome_summary, created_at
            FROM audit_logs
            WHERE tool_name = 'speaker_auth'
            ORDER BY id DESC
            LIMIT 5
            """
        ).fetchall()
        if rows:
            print("Recent speaker_auth audit logs:")
            for r in rows:
                print(f"  - {r['created_at']} | {r['decision']} | {r['args_summary']} | {r['outcome_summary']}")
        else:
            print("No speaker_auth checks logged yet.")
    except sqlite3.Error as error:
        print("[VOICEPRINT DB ERROR]", error)
    finally:
        if conn:
            conn.close()


def run_brady(live_voice: bool = False, wake_word_enabled: bool = False):
    print("\n==========================")
    print("       BRADY v1.1")
    print("==========================")
    print(
        "Type 'exit' to quit. Voice: '/live' continuous, '/mic' 1 turn, "
        "'/speak' TTS, '/enroll' voiceprint, '/unenroll' delete voiceprint, '/voiceprint' status, '/voice_style' voice, '/wake' toggle."
    )

    brain = BradyBrain()
    tts = TTSEngine()
    speaker_auth = SpeakerAuthenticator.create_advanced(threshold=settings.speaker_threshold)
    local_stt = LocalWhisperSTT() if settings.stt_provider in {"auto", "faster_whisper"} else None
    voice = VoiceAssistant(
        brain,
        speaker=tts,
        speaker_auth=speaker_auth,
        require_speaker_auth=settings.speaker_auth_mode,
        local_stt=local_stt,
        wake_word_enabled=wake_word_enabled,
        use_transcript_routing=True,
    )

    vp_status = speaker_auth.get_status("owner")
    print(f"[VOICE] Active TTS profile: {tts.preset_name} ({tts.voice}, pitch={tts.pitch})")
    if vp_status["enrolled"]:
        print(
            f"[VOICEPRINT] Active for 'owner' (engine={vp_status['engine']}, "
            f"samples={vp_status['sample_count']}, threshold={vp_status['threshold']:.2f})"
        )
    else:
        print(
            f"[VOICEPRINT] Not enrolled yet (ready engine={vp_status['engine']}). "
            "Run '/enroll' to lock Brady to your voice."
        )

    speak_enabled = False
    briefing = brain.get_startup_briefing()
    if briefing:
        print("\n[WELCOME BACK]\n" + briefing)

    if live_voice:
        try:
            if local_stt is not None:
                local_stt.ensure_ready_nonblocking()
            if voice.wake_word_enabled:
                tts.speak("Brady is ready. Say Hey Brady to start, or stop listening to exit.")
            else:
                tts.speak("Brady is ready and listening. Say stop listening anytime to exit.")
            voice.run_live_conversation()
        except (KeyboardInterrupt, EOFError):
            pass
        finally:
            brain.cancel_pending_tool()
            brain.end_session()
            print("\nBrady: Live session saved. Goodbye!")
        return
    pending_ids = load_pending_preference_ids()
    active_pending_id = None

    if pending_ids:
        print(f"\n[PERSONALIZATION] {len(pending_ids)} pending preference(s) found.")
        active_pending_id = pending_ids.pop(0)
        if not show_preference_request(active_pending_id):
            active_pending_id = None

    while True:
        if active_pending_id is None:
            fresh_ids = [pid for pid in load_pending_preference_ids() if pid not in pending_ids]
            if fresh_ids:
                pending_ids.extend(fresh_ids)
                active_pending_id = pending_ids.pop(0)
                if not show_preference_request(active_pending_id):
                    active_pending_id = None
        try:
            user_input = input("\nYou: ").strip()
        except (KeyboardInterrupt, EOFError):
            brain.end_session()
            print("\nBrady: Shutting down. Goodbye!")
            break
        if not user_input:
            continue

        if user_input.lower() in {"exit", "quit", "stop"}:
            brain.end_session()
            print("Brady: Shutting down. Goodbye!")
            break

        if active_pending_id is not None:
            confirmation_result = handle_preference_confirmation(active_pending_id, user_input)
            if confirmation_result == "invalid":
                continue

            active_pending_id = None
            if pending_ids:
                active_pending_id = pending_ids.pop(0)
                if not show_preference_request(active_pending_id):
                    active_pending_id = None

            if confirmation_result in {"resolved", "deferred"}:
                continue

        if user_input.lower() == "/live":
            try:
                if local_stt is not None and not local_stt.ensure_ready_nonblocking():
                    print("[STT] Downloading local speech model in background; using fast cloud transcription until ready.")
                mode_hint = (
                    "Say 'Hey Brady' + command, or 'stop listening' / Esc / Q / Ctrl+C to exit ('/wake' to disable wake gate)."
                    if voice.wake_word_enabled
                    else "Continuous listening active (no wake word required). Say 'stop listening' or press Esc / Q / Ctrl+C to exit ('/wake' for wake gate)."
                )
                print(f"[LIVE VOICE] {mode_hint}")
                tts.speak("Switching to live conversation mode.")
                voice.run_live_conversation()
            except (KeyboardInterrupt, EOFError):
                tts.stop()
                brain.cancel_pending_tool()
                print("\nBrady: Exited live conversation mode (back to text prompt).")
            continue

        if user_input.lower() == "/enroll":
            try:
                _run_voiceprint_enrollment(speaker_auth)
            except Exception as error:
                print("[ENROLLMENT ERROR]", redact_secrets(str(error)))
            continue

        if user_input.lower() in {"/unenroll", "/delete_voiceprint"}:
            _delete_voiceprints(speaker_auth)
            continue

        if user_input.lower() in {"/voiceprint", "/auth"}:
            _print_voiceprint_status(speaker_auth)
            continue

        if user_input.lower() == "/wake":
            voice.wake_word_enabled = not voice.wake_word_enabled
            print(f"Brady: Live wake-word gate ('Hey Brady') is now {'ON' if voice.wake_word_enabled else 'OFF'}.")
            continue

        if user_input.lower().startswith("/voice_style"):
            parts = user_input.split(maxsplit=1)
            if len(parts) == 1:
                print(f"Current voice: {tts.preset_name} ({tts.voice}, pitch={tts.pitch}, rate={tts.rate})")
                print("Presets:", ", ".join(f"{k} ({v})" for k, v in POPULAR_EDGE_VOICES.items()))
                print("Usage: /voice_style <preset_or_edge_voice_name>  (try: /voice_style batman)")
            else:
                chosen = tts.set_voice(parts[1].strip())
                print(f"Brady: Voice updated to '{chosen}'.")
                tts.speak("I am Brady. Ready when you are.")
            continue

        if user_input.lower() == "/speak":
            speak_enabled = not speak_enabled
            print(f"Brady: Voice output is now {'ON' if speak_enabled else 'OFF'}.")
            continue

        if user_input.lower() == "/voice":
            print("Brady: Usage: /voice <audio_file_path>")
            continue

        lowered_cmd = user_input.lower()
        is_voice_cmd = lowered_cmd.startswith("/voice ")
        is_mic_cmd = lowered_cmd in {"/mic", "/talk"} or lowered_cmd.startswith("/mic ") or lowered_cmd.startswith("/talk ")

        try:
            if is_mic_cmd:
                parts = user_input.split(maxsplit=1)
                duration_sec = float(parts[1]) if len(parts) > 1 else None
                voice_res = voice.handle_microphone(duration_seconds=duration_sec, speak_reply=False)
                turn = voice_res.turn
                speak_this_turn = True
            elif is_voice_cmd:
                audio_path = user_input[7:].strip().strip('"').strip("'")
                voice_res = voice.handle_voice_file(audio_path, speak_reply=False)
                turn = voice_res.turn
                speak_this_turn = True
            else:
                turn = brain.chat(user_input)
                speak_this_turn = speak_enabled
                threading.Thread(
                    target=lambda msg=user_input: process_user_interaction(msg, brain, quiet=True),
                    daemon=True,
                ).start()

            while turn.approval_request is not None:
                if speak_this_turn:
                    voice.finalize_voice_turn(turn, speak_reply=True)
                req = turn.approval_request
                if req.tool == "power_action":
                    print(f"\n[WARNING — PC POWER ACTION] {req.args}")
                print(f"\n[APPROVAL REQUIRED] Tool: {req.tool} | Args: {req.args}")
                print(f"Reason: {req.reason}")
                choice = input("Allow this action? (yes/no): ").strip().lower()
                while choice not in {"yes", "y", "no", "n"}:
                    choice = input("Please reply 'yes' or 'no': ").strip().lower()
                turn = brain.resolve_pending_tool(approved=choice in {"yes", "y"})

            for event in turn.tool_events:
                print(f"\n[TOOL SELECTED] {event['tool']}")
                print("[TOOL RESULT]", event["result"])
            print("\nBrady:", turn.reply)
            if speak_this_turn:
                voice.finalize_voice_turn(turn, speak_reply=True)
        except (KeyboardInterrupt, EOFError):
            brain.cancel_pending_tool()
            print("\nBrady: Action cancelled.")
        except Exception as error:
            brain.cancel_pending_tool()
            print("\n[AGENT ERROR]", redact_secrets(str(error)))
            print("Brady: Something went wrong. Let's try again.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Brady Personal AI Assistant")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Start directly in hands-free continuous voice conversation mode.",
    )
    parser.add_argument(
        "--wake-word",
        action="store_true",
        help="Require 'Hey Brady' wake word in --live mode (off by default).",
    )
    parser.add_argument(
        "--always-listen",
        action="store_true",
        help="Keep continuous listening without requiring 'Hey Brady' (default behavior).",
    )
    args = parser.parse_args()
    wake_enabled = bool(args.wake_word) and not bool(args.always_listen)
    run_brady(live_voice=args.live, wake_word_enabled=wake_enabled)