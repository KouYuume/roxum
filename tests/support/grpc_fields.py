"""Finite RPCs on these fixtures always use separate initial and terminal fields."""


def check_rpc_fields(initial, trailing, expected):
    # hyper-h2 exposes strings or bytes depending on the client's configuration.
    def values(fields, name):
        return [value for key, value in fields if key in (name, name.encode())]

    http = values(initial, ':status')
    assert http in (['200'], [b'200']), initial
    assert not values(initial, 'grpc-status'), initial
    statuses = values(trailing, 'grpc-status')
    assert statuses == [expected], trailing
