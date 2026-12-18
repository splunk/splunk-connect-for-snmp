from functools import reduce
from typing import List

from celery.utils.log import get_task_logger
from pysnmp.smi.rfc1902 import ObjectIdentity, ObjectType

logger = get_task_logger(__name__)


class Varbind:
    def __init__(self, varbind_list):
        # In case object will be initialized by only on word - 1 element list
        # like Varbind("IF-MIB")
        if isinstance(varbind_list, str):
            varbind_list = [varbind_list]
        self.list = varbind_list
        self.object_identity = ObjectType(ObjectIdentity(*varbind_list))

    def mapping_key(self):
        if len(self.list) == 1:
            return self.list[0]
        elif len(self.list) == 2:
            return f"{self.list[0]}::{self.list[1]}"
        else:
            mib_prefix = f"{self.list[0]}::{self.list[1]}"
            mib_index = ".".join(str(varbind) for varbind in self.list[2:])
            return f"{mib_prefix}.{mib_index}"

    def __repr__(self):
        return f"{self.list}"


class VarBindContainer:
    def __init__(self):
        self.map = {}

    def insert_varbind(self, varbind):
        """
        This function puts varbind in VarBindContainer. We shouldn't keep descriptive elements here when we have general
        ones. For example, when we already have ["TCP-MIB"], there's no need to put ["TCP-MIB", "tcpHCOutSegs"], as it
        is already polled in scope of ["TCP-MIB"].

        :param varbind:
        :return:
        """
        mapping_key = varbind.mapping_key()
        if mapping_key in self.map:
            logger.debug("Element %s already in the varbind container", mapping_key)
            return
        if len(varbind.list) > 1 and varbind.list[0] in self.map:
            logger.debug(
                "Element %s not added as %s is already in the varbind container",
                mapping_key,
                varbind.list[0],
            )
            return
        if len(varbind.list) > 2:
            varbind_tmp = Varbind(varbind.list[:2])
            mapping_key_for_two = varbind_tmp.mapping_key()
            if mapping_key_for_two in self.map:
                logger.debug(
                    "Element %s not added as %s is already in the varbind container",
                    mapping_key,
                    mapping_key_for_two,
                )
                return
        self.map[mapping_key] = varbind

    def return_varbind_keys(self) -> List[str]:
        """
        Returns all keys from the map. When the map is:
        {'IF-MIB::ifOutOctets': ['IF-MIB', 'ifOutOctets'],
         'IF-MIB::ifInOctets': ['IF-MIB', 'ifInOctets'],
         'TCP-MIB::tcpOutRsts': ['TCP-MIB', 'tcpOutRsts']}

         It will return ['IF-MIB:ifOutOctets', 'IF-MIB:ifInOctets', 'TCP-MIB:tcpOutRsts']
        :return:
        """
        return list(self.map.keys())

    def return_varbind_values(self) -> List[Varbind]:
        """
        Returns all values from the map. When the map is:
        {'IF-MIB::ifOutOctets': ['IF-MIB', 'ifOutOctets'],
         'IF-MIB::ifInOctets': ['IF-MIB', 'ifInOctets'],
         'TCP-MIB::tcpOutRsts': ['TCP-MIB', 'tcpOutRsts']}

         It will return [['IF-MIB', 'ifOutOctets'], ['IF-MIB', 'ifInOctets'], ['TCP-MIB', 'tcpOutRsts']]
         Remember, ['IF-MIB', 'ifOutOctets'] objects represent Varbind structures.
        :return:
        """
        return list(self.map.values())

    def get_mib_families(self):
        """
        Gathers all MIB families to load it from mibserver whenever they're missing. When the map is:
        {'IF-MIB::ifOutOctets': ['IF-MIB', 'ifOutOctets'],
         'IF-MIB::ifInOctets': ['IF-MIB', 'ifInOctets'],
         'TCP-MIB::tcpOutRsts': ['TCP-MIB', 'tcpOutRsts']}

         It will return ['IF-MIB, 'TCP-MIB']
        :return:
        """
        mib_families = []
        for varbind in self.map.values():
            mib_families.append(varbind.list[0])
        return mib_families

    def get_profile_mapping(self, profile_name):
        """
        Prepares a ready structure for a further mapping from a resolved varbind to profile. When the map is:
        {'IF-MIB:ifOutOctets': ['IF-MIB', 'ifOutOctets']} and the profile name is "profile"

        it will return {'IF-MIB:ifOutOctets': 'profile'}
        :param profile_name:
        :return:
        """
        varbind_keys = self.return_varbind_keys()
        dict_of_keys_and_profiles = {}
        for varbind_key in varbind_keys:
            dict_of_keys_and_profiles[varbind_key] = profile_name
        return dict_of_keys_and_profiles

    def are_parents_in_map(self, varbind):
        """
        Checks if something that we want to add to a structure is already in some other VarbindContainer.
        :param varbind:
        :return:
        """
        varbind_root, varbind_field = varbind.split("::")
        varbind_field = varbind_field.split(".")[0]
        current_varbinds = self.return_varbind_keys()
        return (
            varbind_root in current_varbinds
            or f"{varbind_root}::{varbind_field}" in current_varbinds
        )

    def __repr__(self):
        return f"{self.map}"

    def __add__(self, other):
        joined_maps = {}
        new_instance = VarBindContainer()
        joined_maps.update(self.map)
        joined_maps.update(other.map)
        key_list = sorted(list(joined_maps.keys()), key=len)
        for varbind_key in key_list:
            new_instance.insert_varbind(joined_maps.get(varbind_key))
        return new_instance

    def return_varbinds(self):
        varbinds = []
        for varbind in self.map:
            varbinds += self.map[varbind]
        return varbinds


class Profile:
    def __init__(self, name, profile_dict):
        self.name = name
        self.type = profile_dict.get("condition", {}).get("type")
        self.varbinds = profile_dict.get("varBinds", None)
        self.varbinds_bulk = VarBindContainer()
        self.varbinds_get = VarBindContainer()
        self.varbinds_bulk_mapping = {}
        self.varbinds_get_mapping = {}

    def process(self):
        if self.type == "walk":
            varbind_obj = Varbind(["SNMPv2-MIB"])
            self.varbinds_bulk.insert_varbind(varbind_obj)
        self.divide_on_bulk_and_get()
        if self.type != "walk":
            self.varbinds_bulk_mapping = self.varbinds_bulk.get_profile_mapping(
                self.name
            )
            self.varbinds_get_mapping = self.varbinds_get.get_profile_mapping(self.name)

    def divide_on_bulk_and_get(self):
        for varbind in sorted(self.varbinds, key=len):
            varbind_obj = Varbind(varbind)
            if len(varbind) < 3:
                self.varbinds_bulk.insert_varbind(varbind_obj)
            else:
                if not self.varbinds_bulk.are_parents_in_map(varbind_obj.mapping_key()):
                    self.varbinds_get.insert_varbind(varbind_obj)

    def get_varbinds(self):
        return self.varbinds_bulk, self.varbinds_get

    def get_mib_families(self):
        return set(
            self.varbinds_bulk.get_mib_families() + self.varbinds_get.get_mib_families()
        )

    def return_mapping_and_varbinds(self):
        varbinds_get = [
            value.object_identity for value in self.varbinds_get.return_varbind_values()
        ]
        varbinds_bulk = [
            value.object_identity
            for value in self.varbinds_bulk.return_varbind_values()
        ]
        return (
            varbinds_get,
            self.varbinds_get_mapping,
            varbinds_bulk,
            self.varbinds_bulk_mapping,
        )

    def __add__(self, other):
        new_instance = Profile(f"{self.name}:{other.name}", {})
        new_instance.varbinds_bulk = self.varbinds_bulk + other.varbinds_bulk
        new_instance.varbinds_get = self.varbinds_get + other.varbinds_get
        new_instance.varbinds_bulk_mapping = self.add_mappings(
            base_mapping=self.varbinds_bulk_mapping,
            incoming_mapping=other.varbinds_bulk_mapping,
        )
        new_instance.varbinds_get_mapping = self.add_mappings(
            base_mapping=self.varbinds_get_mapping,
            incoming_mapping=other.varbinds_get_mapping,
        )
        return new_instance

    def __repr__(self):
        return f"Profile: {self.name}, varbinds_get: {self.varbinds_get}, varbinds_bulk: {self.varbinds_bulk}, varbinds_get_mapping: {self.varbinds_get_mapping}, varbinds_bulk_mapping: {self.varbinds_bulk_mapping}"

    def add_mappings(
        self,
        base_mapping: dict[str, str],
        incoming_mapping: dict[str, str],
    ) -> dict[str, str]:
        """
        Merge two OID-to-profile mappings without modifying either input.

        Each dictionary maps an OID to one or more comma-separated profile
        names. When an OID exists in both dictionaries, each distinct profile
        name is retained once, in first-seen order.

        The previous logic compared the full comma-separated profile string,
        so duplicate profiles could be added when the profile order differed.

        :param base_mapping: Existing OID-to-profile mapping.
        :param incoming_mapping: OID-to-profile mapping to merge into the base.
        :return: A new merged mapping containing distinct profile names.
        """
        merged_profile_names = {
            mapping_key: Profile.unique_profile_names(profile_value)
            for mapping_key, profile_value in base_mapping.items()
        }

        for mapping_key, profile_value in incoming_mapping.items():
            base_profiles = merged_profile_names.get(mapping_key, [])
            incoming_profiles = Profile.unique_profile_names(profile_value)

            base_profile_set = set(base_profiles)
            added_profiles = [
                profile_name
                for profile_name in incoming_profiles
                if profile_name not in base_profile_set
            ]
            result_profiles = base_profiles + added_profiles
            merged_profile_names[mapping_key] = result_profiles

            logger.debug(
                "Profile.add_mappings name=%s key=%s base_profiles=%s "
                "incoming_profiles=%s added_profiles=%s result_profiles=%s",
                self.name,
                mapping_key,
                base_profiles,
                incoming_profiles,
                added_profiles,
                result_profiles,
            )

        return {
            mapping_key: ",".join(profile_names)
            for mapping_key, profile_names in merged_profile_names.items()
        }

    @staticmethod
    def unique_profile_names(profile_value: str) -> list[str]:
        """
        Return unique profile names while preserving their original order.

        :param profile_value: Comma-separated profile names.
        :return: Profile names with empty and duplicate entries removed.
        """
        return list(
            dict.fromkeys(
                profile_name
                for profile_name in profile_value.split(",")
                if profile_name
            )
        )


class ProfileCollection:
    def __init__(self, list_of_profiles):
        self.list_of_profiles_raw = list_of_profiles
        self.list_of_profiles = {}

    def process_profiles(self):
        for profile_name, profile_body in self.list_of_profiles_raw.items():
            current_profile = Profile(profile_name, profile_body)
            current_profile.process()
            self.list_of_profiles[profile_name] = current_profile

    def get_polling_info_from_profiles(self, profiles_names, is_walk=False) -> Profile:
        profiles = [self.get_profile(name) for name in profiles_names]
        if len(profiles) == 1 or is_walk:
            return profiles[0]
        return reduce(self.combine_profiles, profiles)

    def combine_profiles(self, first_profile, second_profile):
        if isinstance(first_profile, Profile) and isinstance(second_profile, Profile):
            return first_profile + second_profile
        elif isinstance(first_profile, Profile):
            return first_profile
        elif isinstance(second_profile, Profile):
            return second_profile

    def update(self, list_of_profiles):
        if self.list_of_profiles_raw == list_of_profiles:
            logger.info("No change in profiles")
        else:
            self.list_of_profiles_raw = list_of_profiles
            self.process_profiles()

    def get_profile(self, profile_name):
        is_profile_conditional = bool("__" in profile_name)
        if profile_name in self.list_of_profiles:
            profile = self.list_of_profiles.get(profile_name)
            if (
                not profile.varbinds
                and profile.type != "walk"
                and not is_profile_conditional
            ):
                logger.warning(
                    "VarBinds section not present inside the profile %s", profile_name
                )
                return {}
            return self.list_of_profiles.get(profile_name)
        else:
            if is_profile_conditional:
                conditional_profile_name = profile_name.split("__")[0]
                logger.warning(
                    "Conditional profile %s initialization in progress...",
                    conditional_profile_name,
                )
            else:
                logger.warning(
                    "There is either profile: %s missing from the configuration, "
                    "or varBinds section not present inside the profile",
                    profile_name,
                )
            return {}
