import os
p = os.path.expanduser("~/.hermes/scripts/check_matrix_rooms.py")
s = open(p).read()
a = "owned by the worker Atlas)"
assert a in s
s = s.replace(a, "the worker Argus's own account)")
b = "Argus became the delivery bot)"
if b in s:
    s = s.replace("Iris x Argus, retired 2026-10-10 (Argus became the delivery bot)", "Iris x Argus room, retired 2026-10-10 (Argus is now the worker and delivery bot)")
open(p, "w").write(s)
print("atlas left:", s.lower().count("atlas"))
