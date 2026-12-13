import yaml
from yangson import DataModel
from yangson.enumerations import ContentType
from yangson.exceptions import SchemaError, SemanticError, YangTypeError, RawMemberError

def verify(config: dict, dest_to_venv: str) -> bool:
    # check connections is correct
    #_verify_connections(config)
    a = yang_verification(config, dest_to_venv, ctype=ContentType.config)
    return a

def verify_running_config(config: dict, dest_to_venv: str = ".env") -> bool:
    """Validate an exported running configuration including config-false state."""
    return yang_verification(config, dest_to_venv, ctype=ContentType.all)

def read_config_tmp(yang_path: str = "config/intent.yaml"):
    with open(yang_path, 'r') as file:
        model = yaml.safe_load(file)
    return model

def yang_verification(model, path_to_venv: str = ".env", *, ctype: ContentType = ContentType.config):
    path_to_default_modules = f"{path_to_venv}/share/yang/modules/ietf" 
    dm = DataModel.from_file('YANG/teras-library.json',["./YANG", path_to_default_modules])
    try:
        inst = dm.from_raw(model)
        inst.validate(ctype=ctype)
    
    except SchemaError as e:
        print(f"[!] Model did not follow schema: {e}")
        return False
    except SemanticError as e:
        print(f"[!] Model did not follow a semantic rule: {e}")
        return False
    except YangTypeError as e:
        print(f"[!] Model did not follow required YANG Type: {e}")
        return False
    except RawMemberError as e:
        print(f"[!] Perhaps you should add the prefix in front of key: {e}")
        return False
    except Exception as e:
        print(f"[!] Miscellaneous errors: {e}")
        return False
    return True
    

if __name__ == "__main__":
    model = read_config_tmp()
    yang_verification(model, ".env")
