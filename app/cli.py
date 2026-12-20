"""Management commands. Usage: python -m app.cli create-admin --email ... [--password ...]"""

import argparse
import asyncio
import getpass
import sys

from app.core.config import get_settings
from app.core.exceptions import ConflictError
from app.db.session import create_engine, create_sessionmaker
from app.models.user import UserRole
from app.repositories.user import UserRepository
from app.services.user import UserService


async def create_admin(email: str, password: str, full_name: str) -> str:
    engine = create_engine(get_settings())
    try:
        async with create_sessionmaker(engine)() as session:
            service = UserService(session)
            try:
                await service.create(
                    email=email, password=password, full_name=full_name, role=UserRole.ADMIN
                )
                return f"Created admin {email}"
            except ConflictError:
                user = await UserRepository(session).get_by_email(email)
                assert user is not None  # noqa: S101
                user.role = UserRole.ADMIN
                user.is_active = True
                await session.commit()
                return f"Promoted existing user {email} to admin"
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    admin = sub.add_parser("create-admin", help="Create an admin user (or promote an existing one)")
    admin.add_argument("--email", required=True)
    admin.add_argument("--password", help="Prompted for if omitted")
    admin.add_argument("--full-name", default="Administrator")
    args = parser.parse_args(argv)

    if args.command == "create-admin":
        password = args.password or getpass.getpass("Password: ")
        if len(password) < 8:
            print("Password must be at least 8 characters", file=sys.stderr)
            return 1
        print(asyncio.run(create_admin(args.email.lower(), password, args.full_name or "Admin")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
