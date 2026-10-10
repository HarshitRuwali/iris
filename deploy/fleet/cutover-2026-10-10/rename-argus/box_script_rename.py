# Lint fixes after the run; logic unchanged.
import os

p = os.path.expanduser("~/.hermes/scripts/check_matrix_rooms.py")
with open(p) as f:
    s = f.read()
a = "owned by the worker Atlas)"
assert a in s
s = s.replace(a, "the worker Argus's own account)")
b = "Argus became the delivery bot)"
if b in s:
    s = s.replace(
        "Iris x Argus, retired 2026-10-10 (Argus became the delivery bot)",
        "Iris x Argus room, retired 2026-10-10 (Argus is now the worker and delivery bot)",
    )
with open(p, "w") as f:
    f.write(s)
print("atlas left:", s.lower().count("atlas"))
