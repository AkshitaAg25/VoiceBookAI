import os
import re
import threading
from dotenv import load_dotenv
from flask import Flask, request, Response, jsonify
from twilio.rest import Client
from twilio.twiml.voice_response import VoiceResponse, Gather

# Reuse existing unmodified project modules
from inputstring import process_request
from Orchestration import execute_appointment

load_dotenv()

app = Flask(__name__)

# Authenticate Twilio using API Key + API Secret + Account SID
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
TWILIO_API_KEY = os.getenv("TWILIO_API_KEY", "").strip()
TWILIO_API_SECRET = os.getenv("TWILIO_API_SECRET", "").strip()
TWILIO_NUMBER = os.getenv("TWILIO_PHONE_NUMBER", "").strip()
NGROK_PUBLIC_URL = os.getenv("NGROK_PUBLIC_URL", "").strip().rstrip("/")
ENABLE_TWILIO_SMS = os.getenv("ENABLE_TWILIO_SMS", "false").strip().lower() == "true"

twilio_client = Client(TWILIO_API_KEY, TWILIO_API_SECRET, TWILIO_ACCOUNT_SID)

# In-memory state keyed by Twilio CallSid
call_sessions = {}
call_transcripts = {}
latest_call_sid = None


@app.after_request
def add_cors_headers(response):
    """Allows frontend polling across origins."""
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


def log_turn(call_sid: str, sender: str, text: str, done: bool = False):
    """Appends a message bubble to the transcript polled by React."""
    global latest_call_sid
    latest_call_sid = call_sid
    if call_sid not in call_transcripts:
        call_transcripts[call_sid] = {"messages": [], "completed": False}
    call_transcripts[call_sid]["messages"].append({"sender": sender, "text": text})
    if done:
        call_transcripts[call_sid]["completed"] = True


def clean_for_twiml_say(text: str) -> str:
    """Strips ANSI escape codes or stray control characters so TwiML XML never fails."""
    no_ansi = re.sub(r"\x1b\[[0-9;]*m", "", str(text))
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", no_ansi).strip()


def normalize_speech_for_extractor(text: str) -> str:
    """
    Converts 'My name is Rahul' or 'I am Rahul' into 'for Rahul' so
    extractinfo.find_name() captures the name on the very first turn.
    """
    return re.sub(
        r"\b(?:my name is|i am|i'm|this is)\s+([A-Za-z]+(?:\s+[A-Za-z]+)?)",
        lambda m: f"for {m.group(1).title()}",
        text,
        flags=re.IGNORECASE,
    )


def send_sms_in_background(call_sid: str, to_number: str, details: dict, status_message: str):
    """Attempts SMS delivery asynchronously so TwiML voice responses never fail or time out."""
    if not ENABLE_TWILIO_SMS or not to_number.startswith("+"):
        return

    task = details.get("task", "appointment")
    if task == "book":
        sms_text = (
            f"Your appointment is coming up on {details.get('date')} "
            f"at {details.get('time')}"
        )
    elif task == "reschedule":
        sms_text = (
            f"Your appointment is coming up on {details.get('new_date')} "
            f"at {details.get('new_time')}"
        )
    else:
        sms_text = f"Voicebook AI: {status_message}"

    try:
        twilio_client.messages.create(
            body=sms_text,
            from_=TWILIO_NUMBER,
            to=to_number,
        )
        log_turn(call_sid, "system", "Confirmation SMS sent.")
    except Exception as sms_err:
        clean_err = clean_for_twiml_say(sms_err)
        print(f"[Twilio SMS Notice]: {clean_err}")
        log_turn(call_sid, "system", "Appointment processed (SMS unavailable on trial account).")


@app.route("/", methods=["GET"])
def health_check():
    return jsonify({
        "status": "running",
        "twilio_number": TWILIO_NUMBER,
        "webhook_url": f"{NGROK_PUBLIC_URL}/twilio/voice",
    })


@app.route("/active-call", methods=["GET"])
def get_active_inbound_call():
    """Returns Twilio number and live transcript of the latest inbound customer call."""
    if not latest_call_sid or latest_call_sid not in call_transcripts:
        return jsonify({
            "twilio_number": TWILIO_NUMBER,
            "call_sid": None,
            "messages": [],
            "completed": False,
        })

    data = call_transcripts[latest_call_sid]
    return jsonify({
        "twilio_number": TWILIO_NUMBER,
        "call_sid": latest_call_sid,
        "messages": data["messages"],
        "completed": data["completed"],
    })


@app.route("/clear-call", methods=["POST"])
def clear_completed_call():
    """Clears the completed call pointer once the dashboard acknowledges it."""
    global latest_call_sid
    latest_call_sid = None
    return jsonify({"status": "cleared"})


@app.route("/voice", methods=["POST"])
def twilio_voice():
    """Multi-turn TwiML speech webhook for incoming customer calls."""
    call_sid = request.form.get("CallSid", "unknown")
    speech_input = request.form.get("SpeechResult", "").strip()
    caller_phone = request.form.get("From", "").strip()
    voice_webhook_url = f"{NGROK_PUBLIC_URL}/twilio/voice"

    if call_sid not in call_sessions:
        call_sessions[call_sid] = {"conversation": "", "missing_fields": [], "retries": 0}

    state = call_sessions[call_sid]
    resp = VoiceResponse()

    try:
        # Turn 1 (or 1 retry on silence): Greeting when customer calls your Twilio number
        if not speech_input:
            if state["retries"] < 1:
                state["retries"] += 1
                greeting = "Hello! Welcome to VoiceBook AI. How can I help with your appointment today?"
                log_turn(call_sid, "agent", greeting)

                gather = Gather(
                    input="speech",
                    action=voice_webhook_url,
                    method="POST",
                    speech_timeout="3",
                    language="en-IN",
                )
                gather.say(greeting)
                resp.append(gather)
                resp.say("I didn't catch that. Let me ask one more time.")
                resp.redirect(voice_webhook_url)
                return Response(str(resp), mimetype="text/xml")
            else:
                resp.say("I still could not hear a response. Please check your microphone and call back. Goodbye.")
                log_turn(call_sid, "system", "Call ended (no response).", done=True)
                call_sessions.pop(call_sid, None)
                return Response(str(resp), mimetype="text/xml")

        state["retries"] = 0
        log_turn(call_sid, "user", speech_input)

        cleaned_speech = normalize_speech_for_extractor(speech_input)

        if state["conversation"] == "":
            conversation = cleaned_speech
        else:
            if "the person's name" in state["missing_fields"] and not cleaned_speech.lower().startswith("for "):
                conversation = state["conversation"] + "\nAdditional information: for " + cleaned_speech
            else:
                conversation = state["conversation"] + "\nAdditional information: " + cleaned_speech

        state["conversation"] = conversation

        result = process_request(conversation)
        state["missing_fields"] = result.get("missing_fields", [])

        if result["status"] == "missing_info":
            agent_reply = clean_for_twiml_say(result["message"])
            log_turn(call_sid, "agent", agent_reply)

            gather = Gather(
                input="speech",
                action=voice_webhook_url,
                method="POST",
                speech_timeout="3",
                language="en-IN",
            )
            gather.say(agent_reply)
            resp.append(gather)
            resp.say("I did not hear a response. Goodbye.")
            log_turn(call_sid, "system", "Call ended (timeout).", done=True)

        elif result["status"] == "ready":
            details = result["details"]
            raw_confirmation = execute_appointment(details)
            confirmation_message = clean_for_twiml_say(
                raw_confirmation or "Your appointment request has been completed."
            )

            # Run SMS asynchronously so SMS errors or latency never affect the voice call
            threading.Thread(
                target=send_sms_in_background,
                args=(call_sid, caller_phone, details, confirmation_message),
                daemon=True,
            ).start()

            final_reply = f"{confirmation_message} Goodbye."
            log_turn(call_sid, "agent", final_reply, done=True)
            resp.say(final_reply)
            call_sessions.pop(call_sid, None)

    except Exception as exc:
        print(f"[Voice Webhook Error]: {exc}")
        resp = VoiceResponse()
        resp.say("Sorry, there was a brief issue processing that request. Please try again. Goodbye.")
        log_turn(call_sid, "system", "Call ended due to processing error.", done=True)
        call_sessions.pop(call_sid, None)

    return Response(str(resp), mimetype="text/xml")


if __name__ == "__main__":
    app.run(debug=True, port=5001)