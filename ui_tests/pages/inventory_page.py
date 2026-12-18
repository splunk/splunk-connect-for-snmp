import time

import pages.helper as helper
import selenium.common.exceptions
from logger.logger import Logger
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from webdriver.webriver_factory import WebDriverFactory

logger = Logger().get_logger()
driver = WebDriverFactory.get_driver()


class InventoryPage:
    def check_if_inventory_table_is_displayed(self):
        logger.info("Check if inventory page is displayed")
        inventory_table_xpath = "//div[@data-test='sc4snmp:inventory-table']"
        inventory_container = driver.find_element(By.XPATH, inventory_table_xpath)
        return inventory_container.is_displayed()

    def check_if_entry_is_on_list(self, host_ip, expected=None):
        logger.info("Checking if host/group entry is configured (is on list)")
        entries_on_list_xpath = "//td[@data-test='sc4snmp:inventory-address']"
        return helper.entry_is_listed(driver, entries_on_list_xpath, host_ip, expected)

    def click_add_new_device_group_button(self):
        logger.info("Click add new device/group entry button")
        add_group_device_button_xpath = (
            "//button[@data-test='sc4snmp:new-item-button']//span//span"
        )
        helper.safe_click(driver, add_group_device_button_xpath)
        time.sleep(3)

    def click_submit_button_for_add_entry(self):
        self._click_submit_button()

    def _click_submit_button(self):
        logger.info("Click submit button")
        add_group_device_item_button_xpath = (
            "//button[@data-test='sc4snmp:form:submit-form-button']"
        )
        helper.submit_form(driver, add_group_device_item_button_xpath)

    def click_submit_button_for_edit_entry(self):
        self._click_submit_button()

    def delete_entry_from_list(self, host_ip):
        logger.info("Removing entry from inventory list: %s", host_ip)
        delete_btn_for_inventory_with_host_ip_xpath = f"//button[@data-test='sc4snmp:inventory-row-delete' and ancestor::tr//td[normalize-space(.)='{host_ip}']]"
        helper.safe_click(driver, delete_btn_for_inventory_with_host_ip_xpath)
        time.sleep(1)
        self.confirm_delete()
        self.close_delete_popup()

    def close_delete_popup(self):
        logger.info("Closing inventory delete popup")
        self._close_notification_popup()

    def _close_notification_popup(self):
        close_inventory_delete_popup_btn_xpath = (
            "//button[@data-test='sc4snmp:errors-modal:cancel-button']"
        )
        helper.safe_click(driver, close_inventory_delete_popup_btn_xpath)
        helper.wait_for_modal_overlay_to_close(driver)

    def close_edit_inventory_entry(self):
        logger.info("Closing inventory edit popup")
        self._close_notification_popup()

    def confirm_delete(self):
        logger.info("Confirm delete entry")
        confirm_delete_xpath = (
            "//button[@data-test='sc4snmp:delete-modal:delete-button']"
        )
        helper.safe_click(driver, confirm_delete_xpath)

    def set_community_string(self, community_string, edit=False):
        logger.info("Set community string: %s", community_string)
        community_input_field_xpath = (
            "//div[@data-test='sc4snmp:form:community-input']//input"
        )
        community_input_field = helper.wait_for_visible(
            driver, community_input_field_xpath
        )
        if edit:
            helper.clear_input(community_input_field)
        community_input_field.send_keys(community_string)

    def click_edit_inventory_entry(self, host_ip):
        logger.info("Edit entry from inventory list with: %s", host_ip)
        edit_inventory_entry_btn_xpath = f"//button[@data-test='sc4snmp:inventory-row-edit' and ancestor::tr//td[normalize-space(.)='{host_ip}']]"
        helper.safe_click(driver, edit_inventory_entry_btn_xpath)

    def get_edit_inventory_notice(self):
        logger.info("Get edited inventory popup text")
        edited_inventory_popup_text_xpath = "//div[@data-test='modal']//div//p"
        edited_inventory_popup_text = helper.wait_for_visible(
            driver, edited_inventory_popup_text_xpath
        )
        return edited_inventory_popup_text.text

    def select_group_inventory_type(self):
        logger.info("Select group inventory type")
        group_inventory_type_btn_xpath = (
            "//button[@data-test='sc4snmp:form:inventory-type-group']"
        )
        group_inventory_type_btn = helper.wait_for_visible(
            driver, group_inventory_type_btn_xpath
        )
        group_inventory_type_btn.click()

    def get_host_missing_error(self):
        logger.info("Get host missing error")
        return self._get_error_for_missing_or_invalid_inventory_field("host_missing")

    def get_community_string_missing_error(self):
        logger.info("Get community string missing error")
        return self._get_error_for_missing_or_invalid_inventory_field(
            "community_string_missing"
        )

    def get_walk_invalid_value_error(self):
        logger.info("Get walk interval invalid value error")
        return self._get_error_for_missing_or_invalid_inventory_field(
            "walk_invalid_value"
        )

    def get_max_oid_to_process_invalid_value_error(self):
        logger.info("Get max OID to process invalid value error")
        return self._get_error_for_missing_or_invalid_inventory_field(
            "max_oid_to_process_invalid_value"
        )

    def _get_error_for_missing_or_invalid_inventory_field(self, field):
        xpath = {
            "host_missing": "//p[@data-test='sc4snmp:ip-group-error']",
            "community_string_missing": "//p[@data-test='sc4snmp:community-error']",
            "walk_invalid_value": "//p[@data-test='sc4snmp:walk-interval-error']",
            "max_oid_to_process_invalid_value": "//p[@data-test='sc4snmp:max-oid-to-process-error']",
        }
        try:
            error_msg = driver.find_element(By.XPATH, xpath[field])
            return error_msg.text
        except selenium.common.exceptions.NoSuchElementException:
            return None

    def edit_device_port(self, port):
        logger.info("set/edit inventory device port: %s", port)
        device_port_field_xpath = "//div[@data-test='sc4snmp:form:port-input']//input"
        port_field = helper.wait_for_visible(driver, device_port_field_xpath)
        helper.clear_input(port_field)
        port_field.send_keys(port)

    def select_snmp_version(self, snmp_version):
        logger.info("set device snmp version: %s", snmp_version)
        options = {
            "1": "//button[@data-test='sc4snmp:form:version-1']",
            "2c": "//button[@data-test='sc4snmp:form:version-2c']",
            "3": "//button[@data-test='sc4snmp:form:version-3']",
        }
        snmp_version_expander_xpath = (
            "//button[@data-test='sc4snmp:form:select-version']"
        )
        expander = helper.wait_for_visible(driver, snmp_version_expander_xpath)
        expander.click()
        time.sleep(1)
        option = helper.wait_for_visible(driver, options[snmp_version])
        option.click()

    def set_host_or_group_name(self, host_ip, edit=False):
        logger.info("Set host/group item name: %s", host_ip)
        self._set_inventory_field("host_group_name", host_ip, edit)

    def set_secret(self, secret, edit=False):
        logger.info("set inventory device secret: %s", secret)
        self._set_inventory_field("secret", secret, edit)

    def set_security_engine(self, security_engine, edit=False):
        logger.info("set inventory device security engine: %s", security_engine)
        self._set_inventory_field("security_engine", security_engine, edit)

    def _set_inventory_field(self, field, value, edit=False):
        xpath = {
            "host_group_name": "//div[@data-test='sc4snmp:form:group-ip-input']//input",
            "secret": "//div[@data-test='sc4snmp:form:secret-input']//input",
            "security_engine": "//div[@data-test='sc4snmp:form:security-engine-input']//input",
        }
        field_input = helper.wait_for_visible(driver, xpath[field])
        if edit:
            helper.clear_input(field_input)
        field_input.send_keys(value)

    def set_walk_interval(self, walk_interval):
        logger.info("set/edit inventory device walk interval: %s", walk_interval)
        sec_engine_field_xpath = (
            "//div[@data-test='sc4snmp:form:walk-interval-input']//input"
        )
        sec_engine = helper.wait_for_visible(driver, sec_engine_field_xpath)
        helper.clear_input(sec_engine)
        sec_engine.send_keys(walk_interval)
        time.sleep(1)

    def set_max_oid_to_process(self, max_oid_to_process):
        logger.info(
            "set/edit inventory device max OID to process: %s", max_oid_to_process
        )
        max_oid_to_process_field_xpath = (
            "//div[@data-test='sc4snmp:form:max-oid-to-process-input']//input"
        )
        max_oid_to_process_field = helper.wait_for_visible(
            driver, max_oid_to_process_field_xpath
        )
        helper.clear_input(max_oid_to_process_field)
        max_oid_to_process_field.send_keys(max_oid_to_process)
        time.sleep(1)

    def set_smart_profiles(self, param):
        logger.info("set inventory device smart profiles enabled to: %s", param)
        if param == "true" or param == "false":
            smart_profile_true_xpath = (
                f"//button[@data-test='sc4snmp:form:smart-profile-{param}']"
            )
            option = helper.wait_for_visible(driver, smart_profile_true_xpath)
            option.click()
        else:
            logger.error(
                "Wrong parameter specified. Expected: true or false, received: %s",
                param,
            )

    def select_profiles(self, profiles, edit=False):
        logger.info("select profiles: %s", profiles)
        profiles_input_xpath = (
            "//div[@data-test='sc4snmp:form:profiles-multiselect']"
            "//input[@data-test='textbox']"
        )
        profile_input = driver.find_element(By.XPATH, profiles_input_xpath)
        if edit:
            profile_options_xpath = "//button[@data-test='selected-option']"
            options = driver.find_elements(By.XPATH, profile_options_xpath)
            for option in options:
                option.click()
                time.sleep(0.5)
        time.sleep(1)
        for profile in profiles:
            profile_input.send_keys(profile)
            profile_input.send_keys(Keys.ENTER)
            time.sleep(2)
            profile_input.send_keys(Keys.ESCAPE)

    def _get_inventory_data(self, host, field):
        field_xpath = {
            "snmp_version": f"//td[@data-test='sc4snmp:inventory-version' and ancestor::tr//td[normalize-space(.)='{host}']]",
            "port": f"//td[@data-test='sc4snmp:inventory-port' and ancestor::tr//td[normalize-space(.)='{host}']]",
            "community_string": f"//td[@data-test='sc4snmp:inventory-community' and ancestor::tr//td[normalize-space(.)='{host}']]",
            "secret": f"//td[@data-test='sc4snmp:inventory-secret' and ancestor::tr//td[normalize-space(.)='{host}']]",
            "security_engine": f"//td[@data-test='sc4snmp:inventory-security-engine' and ancestor::tr//td[normalize-space(.)='{host}']]",
            "walk_interval": f"//td[@data-test='sc4snmp:inventory-walk-interval' and ancestor::tr//td[normalize-space(.)='{host}']]",
            "max_oid_to_process": f"//td[@data-test='sc4snmp:inventory-max-oid-to-process' and ancestor::tr//td[normalize-space(.)='{host}']]",
            "profiles": f"//td[@data-test='sc4snmp:inventory-profiles' and ancestor::tr//td[normalize-space(.)='{host}']]",
            "smart_profiles": f"//td[@data-test='sc4snmp:inventory-smart-profiles' and ancestor::tr//td[normalize-space(.)='{host}']]",
        }
        field = driver.find_element(By.XPATH, field_xpath[field])
        return field.text

    def get_snmp_version_for_entry(self, host):
        logger.info("get %s inventory -> snmp_version", host)
        return self._get_inventory_data(host, "snmp_version")

    def get_port_for_entry(self, host):
        logger.info("get %s inventory -> port", host)
        return self._get_inventory_data(host, "port")

    def get_community_string_for_entry(self, host):
        logger.info("get %s inventory -> community_string", host)
        return self._get_inventory_data(host, "community_string")

    def get_secret_for_entry(self, host):
        logger.info("get %s inventory -> secret", host)
        return self._get_inventory_data(host, "secret")

    def get_security_engine_for_entry(self, host):
        logger.info("get %s inventory -> security_engine", host)
        return self._get_inventory_data(host, "security_engine")

    def get_walk_interval_for_entry(self, host):
        logger.info("get %s inventory -> walk_interval", host)
        return self._get_inventory_data(host, "walk_interval")

    def get_max_oid_to_process_for_entry(self, host):
        logger.info("get %s inventory -> max_oid_to_process", host)
        return self._get_inventory_data(host, "max_oid_to_process")

    def get_profiles_for_entry(self, host):
        logger.info("get %s inventory -> profiles", host)
        return self._get_inventory_data(host, "profiles")

    def get_smart_profiles_for_entry(self, host):
        logger.info("get %s inventory -> smart_profiles", host)
        return self._get_inventory_data(host, "smart_profiles")

    def clear_inventory(self):
        logger.info("remove all inventory entries")
        delete_btn_for_inventory_with_host_ip_xpath = (
            "//button[@data-test='sc4snmp:inventory-row-delete']"
        )
        delete_btns = driver.find_elements(
            By.XPATH, delete_btn_for_inventory_with_host_ip_xpath
        )
        logger.info("Need to remove %s items", len(delete_btns))
        while len(delete_btns) > 0:
            previous_count = len(delete_btns)
            helper.safe_click(driver, delete_btn_for_inventory_with_host_ip_xpath)
            self.confirm_delete()
            self.close_delete_popup()
            WebDriverWait(driver, 30).until(
                lambda current_driver: len(
                    current_driver.find_elements(
                        By.XPATH, delete_btn_for_inventory_with_host_ip_xpath
                    )
                )
                < previous_count
            )
            delete_btns = driver.find_elements(
                By.XPATH, delete_btn_for_inventory_with_host_ip_xpath
            )
            logger.info(" %s more items for removal", len(delete_btns))
