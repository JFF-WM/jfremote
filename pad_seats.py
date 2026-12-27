"""Which player of the PC everybody is: two phones that both call somebody their first player are two."""

import time

from virtual_input import MAX_PADS

STAY_S = 60  # how long a player whose connection dropped is waited for


class PadSeats:
    """`keys` is the VirtualInput. A `phone` is one connection of the phone `device`, a `number` one of
    its own players, from 0."""

    def __init__(self, keys, clock=time.monotonic):
        self._keys, self._clock = keys, clock
        self._seats = {}  # player -> (device, number)
        self._users = {}  # player -> the phone, while it is there
        self._gone = {}  # player -> since when it is not

    def take(self, phone, device, number, plays=True):
        """`(player, new)`, None when every place is taken. Letting go of something, which is not
        `plays`, takes none."""
        if number not in range(MAX_PADS):
            raise ValueError(f"no gamepad {number!r}")
        seat = device, number
        player = next((p for p, taken in self._seats.items() if taken == seat), None)
        new = player is None
        if new:
            if not plays:
                return None
            # nobody waits for the one who left when nobody else plays
            free = (p for p in range(MAX_PADS) if p not in (self._seats if self._users else self._users))
            player = next(free, None)
            if player is None:
                return None
            self._seats[player] = seat
        self._users[player] = phone
        self._gone.pop(player, None)
        return player, new

    def user(self, player):
        """`(phone, its number)` of a player, None when nobody is."""
        phone = self._users.get(player)
        return phone and (phone, self._seats[player][1])

    def let_go(self, phone, number=None, left=False):
        """Lets go of all that a phone holds, or one of its players. With `left` the place is free."""
        for player in [p for p, user in self._users.items() if user is phone]:
            if number in (None, self._seats[player][1]):
                del self._users[player]
                self._gone[player] = self._clock()
                if left:
                    self._free(player)
                self._keys.gamepad_reset(player)

    def _free(self, player):
        self._seats.pop(player, None)
        self._gone.pop(player, None)

    def close_spare(self):
        """The first gamepad always stays, many games look for one only when they start."""
        for player, since in list(self._gone.items()):
            if self._clock() - since >= STAY_S:
                self._free(player)
        for player in self._keys.gamepads():
            if player and player not in self._seats:
                self._keys.gamepad_close(player)
