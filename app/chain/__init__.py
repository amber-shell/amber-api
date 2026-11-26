# app/chain - everything related to the TON blockchain.
#
# The web API imports only safe parts from here (escrow address, reading, enqueueing operations).
# The operator key (sending transactions) is held only by the worker (app/worker.py, operator_wallet.py).
