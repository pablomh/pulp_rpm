from django.db import connection

WORK_SHARE_LIMIT = 0.1  # measured safe band; catches both kernel losses
DEPENDENCY_WEIGHT = 0.00000408  # measured full-load cost per requires/provides entry, in seconds
FILE_WEIGHT = 0.00000233  # measured full-load cost per file entry, in seconds
WORK_UNITS_PER_BYTE = 0.0000001835  # measured bytes-to-work ratio, 0.152-0.205 us/byte


class Fallback(Exception):
    reason = property(str)


class WorkShare:
    def __init__(self, unlimited=False, threshold=WORK_SHARE_LIMIT):
        self.unlimited = unlimited
        self.threshold = threshold
        self.spent = 0.0
        self._facts = ()
        self._total = None

    def attach(self, facts):
        self._facts = tuple(facts)

    @property
    def total_units(self):
        if self._total is None:
            self._total = sum(fact.stored_bytes for fact in self._facts) * WORK_UNITS_PER_BYTE
        return self._total

    def check(self, projected):
        if self.unlimited:
            return
        if self.spent + projected > self.total_units * self.threshold:
            raise Fallback("work share exceeded")

    def set_timeout(self):
        if self.unlimited:
            return
        budget = self.total_units
        if budget <= 0:
            raise Fallback("work share exceeded")
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = %s", [max(1, int(budget * 1000))])

    def limit(self):
        if self.unlimited:
            return None
        remaining = self.total_units * self.threshold - self.spent
        return max(1, int(max(0.0, remaining) / min(DEPENDENCY_WEIGHT, FILE_WEIGHT)))
