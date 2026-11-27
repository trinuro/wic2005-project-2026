import yaml
import argparse
import pyroute2
import subprocess
import docker
import ipaddress
import traceback

hosts = []
client = None
docker_containers = []
ipr_host = None
underlay_address = ipaddress.ip_network("10.0.0.0/8")

def read_config():
    configuration_dir = "config"
    try:
        with open(f"{configuration_dir}/intent.yaml", 'r') as file:
            config = yaml.safe_load(file) 
    except FileNotFoundError as e:
        print("[!] intent.yaml not found. Copy intent.yaml.example into intent.yaml and define your desired network topology!")
        return
    except Exception as e:
        print("[!]", str(e))
        return
    return config

def init():
    global client, ipr_host
    client = docker.from_env()
    ipr_host = pyroute2.IPRoute()

def setup():
    global hosts, client, docker_containers
    hosts = ["red1", "red2"]
    for host in hosts:
        #output = subprocess.run(["docker", "run", "--network=none", "--name", host, "-dit", "alpine:latest"], capture_output=True, text=True)
        try:
            container = client.containers.run("alpine:latest", network="none", name=host, detach=True, tty=True, remove=True)
        except docker.errors.ContainerError:
            print("[!] Container returned with an error! ", str(e))
            return
        except docker.errors.ImageNotFound:
            print(f"[!] Image not found. {str(e)}")
            return
        except docker.errors.APIError:
            print(f"[!] Docker API error. Are you running as root? {str(e)}")
            return
        docker_containers.append(container)

        container_id = container.id
        print("[+] Built", host, ", ID:", container_id[:8])

def get_ns(PID: int):
    ns = pyroute2.NetNS(f"/proc/{PID}/ns/net") # get namespace net
    a = ns.get_links()
    print(a)

def configure_veth():
    global ipr_host, connections, hosts, underlay_address
    connections = [["red1", "red2"]]
    for index, c in enumerate(connections):
        src, dst = c
        src_veth_name = f"v{index}-{src}"
        dst_veth_name = f"v{index}-{dst}"
        ipr_host.link("add", ifname=src_veth_name, kind="veth", peer=dst_veth_name)
        dst_veth, src_veth = ipr_host.poll(ipr_host.link, 'dump', timeout=10, ifname=lambda x:x in (src_veth_name, dst_veth_name))
        print(f"[+] Created veth pair {dst_veth_name} and {src_veth_name}")

        try:
            src_pid = client.containers.get(src).attrs["State"]["Pid"]
            dst_pid = client.containers.get(dst).attrs["State"]["Pid"]
            #print(src_pid, dst_pid)
        except docker.errors.NotFound as e:
            print(f"[!] Docker container is not found! {str(e)}")
            return
        except docker.errors.APIError as e:
            print(f"[!] Docker API error. Are you running as root? {str(e)}")
            return

        ipr_host.link('set', index=dst_veth['index'], net_ns_fd=f"/proc/{dst_pid}/ns/net")
        ipr_host.link('set', index=src_veth['index'], net_ns_fd=f"/proc/{src_pid}/ns/net")
        print(f"[+] Set veth interfaces to respective hosts")

        #print(underlay_address[0], underlay_address.prefixlen)
        # Get all the new links and set IP address. Finally, turn it on.
        ipr_src = pyroute2.IPRoute(netns=f"/proc/{src_pid}/ns/net")
        ipr_dst = pyroute2.IPRoute(netns=f"/proc/{dst_pid}/ns/net")
        
        new_name_src = ipr_src.get_links(ifname=src_veth_name)
        new_name_dst = ipr_dst.get_links(ifname=dst_veth_name)
        
        ipr_src.addr('add', index=new_name_src, address=str(underlay_address[1]), mask = 30 )
        ipr_src.link('set', index=new_name_src, state='up')
        
        ipr_dst.addr('add', index=new_name_dst, address=str(underlay_address[2]), mask = 30 )
        ipr_dst.link('set', index=new_name_dst, state='up')
        print(f"[+] Set IP address on each host")

def shutdown():
    global docker_containers
    for host in docker_containers:
        #output = subprocess.run(["docker", "stop", host], capture_output=True, text=True)
        name = host.name
        try:
            host.stop()
        except docker.errors.APIError:
            print(f"[!] Docker API error. Are you running as root? {str(e)}")
            return

        print(f"[+] Removed {name}")

    print(f"[+] Successfully removed the network")

def main():
    init()
    setup()
    try:
        configure_veth()
        while True:
            breakme = input("Exit? ")
            if breakme == "y" or "yes":
                break
    except Exception as e:
        traceback.print_exception(e)
    finally:
        shutdown()

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    args = parser.parse_args()
    main()
