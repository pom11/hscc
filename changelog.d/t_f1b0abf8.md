kind: Fixed

`hscc bootstrap` no longer prints "OPERATOR DRIFT" for files nobody edited: a
normal upgrade is now compared against what the last install wrote, so only a
file you actually changed is kept aside (in the folder the warning names). The
first upgrade after this fix keeps any differing files as before and prints
one plain line instead of the warning.
