import argparse
import traceback
from network import Network, InvalidConfigError


def main(args):
    try: 
        network = Network(args.intent_file, args.venv)
        if args.verify: 
            # Return as soon as network object can be initialized
            return
    except InvalidConfigError as e:
        print(e)
        return
    except Exception as e:
        traceback.print_exception(e)
        return


    try:

        ipv4_underlay = True if args.underlay == "ipv4" else False
        if args.static: 
            network.build_static(ipv4_underlay=ipv4_underlay)
        else:
            print(f"[!] Nothing is built!")
        while True:
            breakme = input("Exit [y/n]? ")
            if breakme in ("y", "yes"):
                break
    except Exception as e:
        traceback.print_exception(e)

    finally:
        network.shutdown() 

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--static", action="store_true", help="Create a static network")
    parser.add_argument("--intent-file", "-f", type=str, help="Path to intent file. Defaults to config/intent.yaml", default="config/intent.yaml")
    parser.add_argument("--venv", type=str, help="Path to virtual environment. Defaults to .env", default=".env")
    parser.add_argument("--underlay", type=str, choices=["ipv4", "ipv6"], help="Choose the desired underlay network address type", default="ipv4")
    parser.add_argument("--verify", action="store_true", help="Verify that intent file is valid")
    args = parser.parse_args()
    main(args)
