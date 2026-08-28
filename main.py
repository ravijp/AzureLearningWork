"""Container entry point. The zip is flat at the root, so this sits beside hosted/.

Kept to one line of real work on purpose: Foundry's entry_point is
["python", "main.py"], and anything clever here is something that can fail before
the server is listening and take the readiness probe down with it.
"""

from hosted.main import app

if __name__ == "__main__":
    app.run()
