import os
from werkzeug.middleware.dispatcher import DispatcherMiddleware
from Orchestration import app as main_app
from twilio_server import app as twilio_app

# Mount /twilio routes onto the main Flask dashboard app
application = DispatcherMiddleware(main_app, {
    "/twilio": twilio_app
})

if __name__ == "__main__":
    from werkzeug.serving import run_simple
    port = int(os.environ.get("PORT", 5000))
    run_simple("0.0.0.0", port, application)