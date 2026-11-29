import ipaddress
import itertools
from typing import Iterator, Tuple, Union

NetworkType = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]

def partition_network(
    cidr_network: Union[str, NetworkType],
    reserved_prefix: int,
    remaining_prefix: int,
) -> Tuple[NetworkType, Iterator[NetworkType]]:
    """
    Reserves the first subnet of size `reserved_prefix` from `cidr_network`,
    and yields the rest of the network divided into subnets of `remaining_prefix`.

    :param cidr_network: Base network (e.g. "10.0.0.0/8" or an ipaddress object).
    :param reserved_prefix: Prefix length of the reserved block (e.g. 24).
    :param remaining_prefix: Prefix length of the remaining subnets (e.g. 30).
    :return: A tuple of (reserved_network, remaining_subnets_iterator).
    """
    # Normalize input into an IPv4Network or IPv6Network object
    if isinstance(cidr_network, str):
        network = ipaddress.ip_network(cidr_network)
    else:
        network = cidr_network

    # Validation
    if not (network.prefixlen <= reserved_prefix <= remaining_prefix <= network.max_prefixlen):
        raise ValueError(
            f"Prefix lengths must satisfy: "
            f"base ({network.prefixlen}) <= reserved ({reserved_prefix}) "
            f"<= remaining ({remaining_prefix}) <= max ({network.max_prefixlen})"
        )

    # 1. Get the first reserved subnet
    reserved_net = next(network.subnets(new_prefix=reserved_prefix))

    # 2. Calculate how many remaining-sized subnets fit inside the reserved block
    subnets_to_skip = 2 ** (remaining_prefix - reserved_prefix)

    # 3. Create lazy generator for all subnets and skip the reserved space
    all_subnets = network.subnets(new_prefix=remaining_prefix)
    remaining_subnets = itertools.islice(all_subnets, subnets_to_skip, None)

    return reserved_net, remaining_subnets

# Call the function
reserved, remaining = partition_network(
    cidr_network="10.0.0.0/24",
    reserved_prefix=25,
    remaining_prefix=30
)

print(f"Reserved Network: {reserved}")
# Output: Reserved Network: 10.0.0.0/24

print("\nFirst 3 remaining subnets:")
for subnet in itertools.islice(remaining, 3):
    print(subnet)
