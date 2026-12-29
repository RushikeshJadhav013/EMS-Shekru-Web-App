from datetime import datetime, timedelta, timezone
from jose import jwt
from app.core.config import settings


def create_token(data: dict, expires_delta: timedelta):
    """Encode a JWT with a standard UTC epoch expiration claim."""
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + expires_delta
    to_encode.update({"exp": int(expire.timestamp())})
    encoded_jwt = jwt.encode(to_encode, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)
    return encoded_jwt
