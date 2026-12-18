
import asyncio
from livekit import api
from app.core.config import settings


async def test_connection():
    lkapi = api.LiveKitAPI(
        settings.LIVEKIT_URL,
        settings.LIVEKIT_API_KEY,
        settings.LIVEKIT_API_SECRET,
    )

    room_name = "staffly-connection-test"

    try:
        room = await lkapi.room.create_room(
            api.CreateRoomRequest(name=room_name)
        )
        print("LiveKit Cloud connection: SUCCESS")
        print("Room created:", room.name)

        await lkapi.room.delete_room(
            api.DeleteRoomRequest(room=room_name)
        )
        print("Temporary test room deleted successfully.")

    except Exception as e:
        print("LiveKit connection failed:", str(e))

    finally:
        await lkapi.aclose()


if __name__ == "__main__":
    asyncio.run(test_connection())
