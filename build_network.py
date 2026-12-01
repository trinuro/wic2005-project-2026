import argparse
from network import Network

def main(args):
    network = Network(args.intent_file)
    try:
        if args.static: 
            network.build_static()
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
    parser.add_argument("--intent-file", type=str, help="Path to intent file. Defaults to config/intent.yaml", default="config/intent.yaml")
    args = parser.parse_args()
    main(args)
