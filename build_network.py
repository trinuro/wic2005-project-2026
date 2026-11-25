import yaml

def main():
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
    print(config)

if __name__ == "__main__":
    main()
