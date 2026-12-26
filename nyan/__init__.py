from dotenv import load_dotenv

from nyan.limits import apply_load_limits

load_dotenv()
# After load_dotenv, so .env can set NYAN_THREADS and NYAN_PRIORITY
apply_load_limits()
