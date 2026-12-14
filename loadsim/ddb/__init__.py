"""DynamoDB support: the second database engine the simulator can load.

A DynamoDB "database" in the config is a set of tables sharing a prefix
(default loadsim-): orders, counters and events. Problems show up as
throttling and transaction conflicts rather than CPU, connections or locks.
"""
