"""Keep a developer's own .env out of the tests: src loads it when imported."""

import dotenv

dotenv.load_dotenv = lambda *args, **kwargs: False
