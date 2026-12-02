def verify(config: dict):
    # check connections is correct
    _verify_connections(config)

def _verify_connections(config):
    connections = config["connections"]
    h2s_cons = connections["host-to-switch"]
    s2s_cons = connections["switch-to-switch"]
    switches = [device["name"] for device in config["underlay"]["devices"] if device["type"] in ("bridge", "switch")]
    hosts = []
    for tenant in config["tenants"]:
        for host in tenant["hosts"]:
            hosts.append(host["name"])
    # each switch needs to be connected to at least 2 switches (if #switches > 2)
    no_of_cons = {}
    for switch in switches:
        no_of_cons[switch] = 0

    if(len(switches) > 2):
        for con in s2s_cons:
            for device in con:
                try:
                    no_of_cons[device] += 1
                except KeyError:
                    print(f"[!] Device is not defined in underlay->devices!")
                    raise Exception
                #print(no_of_cons)
        # make sure all cons > 1
        flag = []
        for device, frequency in no_of_cons.items():
            if(frequency < 2):
                flag.append(device)
        if len(flag) > 0:
            print(f"{", ".join(flag)} has no backup path or is not connected to any switches!")
            raise Exception
    elif(len(switches)==2):
        pass
    # each host must be connected to 1 switch only.
    #print(hosts)
    hosts_copy = hosts.copy()
    for con in h2s_cons:
        src, dst = con
        if src in hosts and dst in hosts:
            print(f"Both devices {con} are hosts! Host cannot connect to hosts!")
            raise Exception
        for host in hosts:
            if host in con:
                try:
                    hosts_copy.remove(host)
                except ValueError:
                    print(f"{host} is duplicated!")
                    raise Exception
    if len(hosts_copy)>0:
        print(f"Not all hosts have connection. Check!")
        raise Exception
