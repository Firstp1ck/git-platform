"""Independent Linux Actions supervisor (M2).

Communicates with the Django control plane strictly over authenticated HTTP.
Has no Django imports, database access, web cookies, secret key, host home
mount, bare repository access, or privileged container socket.
"""
