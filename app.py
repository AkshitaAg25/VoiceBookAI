import os
from werkzeug.middleware.dispatcher import DispatcherMiddleware
from werkzeug.wrappers import Response
from Orchestration import app as main_app
from twilio_server import app as twilio_app

base_app = DispatcherMiddleware(main_app, {
    "/twilio": twilio_app
})

def application(environ, start_response):
    if environ.get("PATH_INFO") == "/config.js":
        for path in ("/etc/secrets/config.js", "config.js", os.path.join("Frontend", "config.js")):
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    res = Response(f.read(), mimetype="application/javascript")
                    return res(environ, start_response)
    return base_app(environ, start_response)

if __name__ == "__main__":
    from werkzeug.serving import run_simple
    port = int(os.environ.get("PORT", 5000))
    run_simple("0.0.0.0", port, application)