"""Security primitives shared by the gateway and the control API.

Small modules, each of which the services must agree on exactly, which is
why they live in one place rather than as two copies with matching test vectors:

- ``egress``: which upstream URLs may ever be called (SPEC.md sections 6.4, 13.4).
- ``virtual_keys``: the format and hash of a Tenax virtual key (section 13.2).
- ``vault``: sealing provider credentials so that the control plane can store
  them but only the gateway can read them (section 13.2).
- ``lab_data``: sealing Tenax Lab's evaluation items the same way, under separate
  keys, so the control API can store them and only the Lab worker reads them
  (section 7.8).
"""
