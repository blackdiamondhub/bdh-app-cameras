"""Mint credentials for the #118 poster A/B (b20 only; b21 removes this).

    manage.py cameras_trial mint-control --ttl 3h
    manage.py cameras_trial mint-load --arm blur [--count 12] [--ttl 3h]

Each credential is printed once, one per line; only its hash is stored.
"""

from django.core.management.base import BaseCommand, CommandError

from cameras import trial


def _ttl(value):
    value = value.strip().lower()
    unit = {'s': 1, 'm': 60, 'h': 3600}.get(value[-1:], None)
    try:
        return int(value[:-1]) * unit if unit else int(value)
    except ValueError:
        raise CommandError(f"bad --ttl {value!r}") from None


class Command(BaseCommand):
    help = "Mint A/B trial credentials (control token or per-load ids)."

    def add_arguments(self, parser):
        parser.add_argument('kind', choices=('mint-control', 'mint-load'))
        parser.add_argument('--arm', choices=trial.ARMS)
        parser.add_argument('--count', type=int, default=1)
        parser.add_argument('--ttl', default='3h')

    def handle(self, *args, kind, arm, count, ttl, **opts):
        ttl = _ttl(ttl)
        if kind == 'mint-control':
            self.stdout.write(trial.mint_control(ttl))
            return
        if not arm:
            raise CommandError("mint-load needs --arm")
        for _ in range(max(1, min(count, 200))):
            self.stdout.write(trial.mint_load(arm, ttl))
