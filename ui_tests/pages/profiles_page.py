import time

import pages.helper as helper
from logger.logger import Logger
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from webdriver.webriver_factory import WebDriverFactory

logger = Logger().get_logger()
driver = WebDriverFactory.get_driver()


class ProfilesPage:
    def check_if_profiles_table_is_displayed(self):
        logger.info("Check if profiles page is displayed")
        profiles_table_xpath = "//div[@data-test='sc4snmp:profiles-table']"
        profiles_container = driver.find_element(By.XPATH, profiles_table_xpath)
        return profiles_container.is_displayed()

    def click_add_profile_button(self):
        logger.info("Click Add New Profile button")
        xpath = "//button[@data-test='sc4snmp:new-item-button']"
        helper.safe_click(driver, xpath)

    def click_submit_button(self):
        logger.info("Click Submit button")
        xpath = "//button[@data-test='sc4snmp:form:submit-form-button']"
        helper.submit_form(driver, xpath)

    def select_profile_type(self, profile_type):
        logger.info("Set profile type: %s", profile_type)
        profiles = {
            "standard": "//button[@data-test='sc4snmp:form:condition-standard']",
            "base": "//button[@data-test='sc4snmp:form:condition-base']",
            "smart": "//button[@data-test='sc4snmp:form:condition-smart']",
            "walk": "//button[@data-test='sc4snmp:form:condition-walk']",
            "conditional": "//button[@data-test='sc4snmp:form:condition-conditional']",
        }
        profile_type_expander_xpath = (
            "//button[@data-test='sc4snmp:form:select-condition']"
        )
        expander = helper.wait_for_visible(driver, profile_type_expander_xpath)
        expander.click()
        option = helper.wait_for_visible(driver, profiles[profile_type])
        option.click()

    def set_frequency(self, freq_value):
        logger.info("Setting profile frequency: %s", freq_value)
        xpath = "//div[@data-test='sc4snmp:form:frequency-input']//input"
        freq_field = helper.wait_for_visible(driver, xpath)
        helper.clear_input(freq_field)
        # freq_field.send_keys(Keys.BACKSPACE)  # clear() is not working here
        freq_field.send_keys(freq_value)

    def set_profile_name(self, name):
        logger.info("Setting profile name: %s", name)
        xpath = "//div[@data-test='sc4snmp:form:profile-name-input']//input"
        name_input = helper.wait_for_visible(driver, xpath)
        helper.clear_input(name_input)  # this is useful when editing profile name
        name_input.send_keys(name)

    def add_varbind(self, mcomponent, mobject=None, mindex=None):
        logger.info("Adding varBind: %s", (mcomponent, mobject, mindex))
        add_varbind_button_xpath = "//div[@data-test='sc4snmp:form:add-varbinds']//span[contains(text(),'Add varBind')]"
        varbind_row_xpath = "//div[@data-test='sc4snmp:form:varbind-row']"
        previous_count = len(driver.find_elements(By.XPATH, varbind_row_xpath))
        helper.safe_click(driver, add_varbind_button_xpath)
        varbinds_rows = WebDriverWait(driver, 30).until(
            lambda current_driver: (
                rows
                if len(
                    rows := current_driver.find_elements(By.XPATH, varbind_row_xpath)
                )
                == previous_count + 1
                else False
            )
        )
        component_xpath = (
            "//div[@data-test='sc4snmp:form:varbind-mib-component-input']/input"
        )
        component_input = varbinds_rows[-1].find_element(By.XPATH, component_xpath)
        component_input.send_keys(mcomponent)
        if mobject is not None:
            object_xpath = (
                "//div[@data-test='sc4snmp:form:varbind-mib-object-input']/input"
            )
            object_input = varbinds_rows[-1].find_element(By.XPATH, object_xpath)
            object_input.send_keys(mobject)
        if mindex is not None:
            index_xpath = (
                "//div[@data-test='sc4snmp:form:varbind-mib-index-input']/input"
            )
            index_input = varbinds_rows[-1].find_element(By.XPATH, index_xpath)
            index_input.send_keys(mindex)

    def edit_varbind(self, new_mcomponent, new_mobject, new_mindex):
        logger.info(
            "Editing varBind new values: %s, %s, %s",
            new_mcomponent,
            new_mobject,
            new_mindex,
        )
        varbind_row_xpath = "//div[@data-test='sc4snmp:form:varbind-row']"
        varbinds_row = helper.wait_for_visible(driver, varbind_row_xpath)
        component_xpath = (
            "//div[@data-test='sc4snmp:form:varbind-mib-component-input']/input"
        )
        component_input = varbinds_row.find_element(By.XPATH, component_xpath)
        helper.clear_input(component_input)
        component_input.send_keys(new_mcomponent)

        object_xpath = "//div[@data-test='sc4snmp:form:varbind-mib-object-input']/input"
        object_input = varbinds_row.find_element(By.XPATH, object_xpath)
        helper.clear_input(object_input)
        object_input.send_keys(new_mobject)

        index_xpath = "//div[@data-test='sc4snmp:form:varbind-mib-index-input']/input"
        index_input = varbinds_row.find_element(By.XPATH, index_xpath)
        helper.clear_input(index_input)
        index_input.send_keys(new_mindex)

    def check_if_profile_is_configured(self, profile_name, expected=None):
        logger.info("Checking if profile is on profiles list: %s", profile_name)
        profiles_name_xpath = "//td[@data-test='sc4snmp:profile-name']"
        return helper.entry_is_listed(
            driver, profiles_name_xpath, profile_name, expected
        )

    def delete_profile_from_list(self, profile_name):
        logger.info("Removing profile from profiles list: %s", profile_name)
        self.click_delete_profile_button(profile_name)
        self._confirm_delete_profile()
        self.close_profile_delete_popup()

    def click_delete_profile_button(self, profile_name):
        logger.info("click delete profile button -> %s", profile_name)
        delete_btn_for_profile_with_name_xpath = f"//button[@data-test='sc4snmp:profile-row-delete' and ancestor::tr//td[normalize-space(.)='{profile_name}']]"
        helper.safe_click(driver, delete_btn_for_profile_with_name_xpath)
        time.sleep(1)

    def _confirm_delete_profile(self):
        confirm_delete_xpath = (
            "//button[@data-test='sc4snmp:delete-modal:delete-button']"
        )
        helper.safe_click(driver, confirm_delete_xpath)

    def close_profile_delete_popup(self):
        logger.info("Closing profile delete popup")
        close_profile_delete_popup_btn_xpath = (
            "//button[@data-test='sc4snmp:errors-modal:cancel-button']"
        )
        helper.safe_click(driver, close_profile_delete_popup_btn_xpath)
        helper.wait_for_modal_overlay_to_close(driver)

    def get_profile_type_for_profile_entry(self, profile_name):
        logger.info("getting profile type for profile %s", profile_name)
        profile_type_for_profile_with_name_xpath = f"//td[@data-test='sc4snmp:profile-type' and ancestor::tr//td[normalize-space(.)='{profile_name}']]"
        profile_type = driver.find_element(
            By.XPATH, profile_type_for_profile_with_name_xpath
        )
        return profile_type.text

    def set_smart_profile_field(self, field_value):
        logger.info("Setting smart profile field %s", field_value)
        smart_profile_field_xpath = (
            "//div[@data-test='sc4snmp:form:condition-field-input']//input"
        )
        field = helper.wait_for_visible(driver, smart_profile_field_xpath)
        field.send_keys(field_value)

    def add_smart_profile_pattern(self, pattern):
        logger.info("Add smart profile pattern %s", pattern)
        add_pattern_button_xpath = "//span[contains(text(),'Add pattern')]"
        add_pattern_button = helper.wait_for_visible(driver, add_pattern_button_xpath)
        add_pattern_button.click()
        time.sleep(1)
        pattern_row_xpath = "//div[@data-test='sc4snmp:form:field-pattern']//input"
        pattern_rows = driver.find_elements(By.XPATH, pattern_row_xpath)
        pattern_rows[-1].send_keys(pattern)

    def check_if_frequency_setting_field_is_visible(self):
        logger.info("Checking if frequency setting field is visible")
        xpath = "//div[@data-test='sc4snmp:form:frequency-input']//input"
        try:
            freq_field = driver.find_element(By.XPATH, xpath)
            return freq_field.is_displayed()
        except Exception:
            return False

    def add_condition(self, field_value, operation, value):
        logger.info("Adding condition: %s, %s, %s", field_value, operation, value)
        add_condition_button_xpath = (
            "//div[@data-test='sc4snmp:form:add-conditional-profile']//button"
        )
        add_condition_btn = helper.wait_for_visible(driver, add_condition_button_xpath)
        add_condition_btn.click()
        time.sleep(1)
        # set field
        set_field_xpath = "//div[@data-test='sc4snmp:form:conditional-field']//input"
        field = helper.wait_for_visible(driver, set_field_xpath)
        field.send_keys(field_value)
        # select operation
        operation_expander_xpath = (
            "//button[@data-test='sc4snmp:form:conditional-select-operation']"
        )
        operation_expander = helper.wait_for_visible(driver, operation_expander_xpath)
        operation_expander.click()
        operation_option_xpath = (
            f"//button[@data-test='sc4snmp:form:conditional-{operation}']"
        )
        operation_option = helper.wait_for_visible(driver, operation_option_xpath)
        operation_option.click()
        # set value
        value_field_xpath = (
            "//div[@data-test='sc4snmp:form:conditional-condition']//input"
        )
        value_field = helper.wait_for_visible(driver, value_field_xpath)
        value_field.send_keys(value)

    def click_edit_profile(self, profile_name):
        logger.info("Edit profile: %s", profile_name)
        edit_btn_for_profile_with_name_xpath = f"//button[@data-test='sc4snmp:profile-row-edit' and ancestor::tr//td[normalize-space(.)='{profile_name}']]"
        helper.safe_click(driver, edit_btn_for_profile_with_name_xpath)
        time.sleep(1)

    def close_edited_profile_popup(self):
        logger.info("Closing edited profile popup")
        close_popup_btn_xpath = (
            "//button[@data-test='sc4snmp:errors-modal:cancel-button']"
        )
        helper.safe_click(driver, close_popup_btn_xpath)
        helper.wait_for_modal_overlay_to_close(driver)

    def get_submit_edited_profile_text(self):
        logger.info("Get submit edited profile popup text")
        edited_profile_popup_text_xpath = "//div[@data-test='modal']//div//p"
        edited_profile_popup_text = helper.wait_for_visible(
            driver, edited_profile_popup_text_xpath
        )
        return edited_profile_popup_text.text

    def get_profile_freq(self, profile_name):
        logger.info("Get profile frequency %s", profile_name)
        profile_freq_xpath = f"//td[@data-test='sc4snmp:profile-frequency' and ancestor::tr//td[normalize-space(.)='{profile_name}']]"
        profile_freq = driver.find_element(By.XPATH, profile_freq_xpath)
        return profile_freq.text

    def expand_profile(self, profile_name):
        logger.info("Clik profile expand button: %s", profile_name)
        profile_expand_btn_xpath = f"//tr[@data-test='sc4snmp:profile-row' and child::td[normalize-space(.)='{profile_name}']]//td[@data-test='expand']"
        profile_expand_btn = driver.find_element(By.XPATH, profile_expand_btn_xpath)
        profile_expand_btn.click()
        time.sleep(1)

    def get_profile_varbind(self, profile_name):
        logger.info("Get profile varBind %s", profile_name)
        profile_mcomponent_xpath = (
            "//td[@data-test='sc4snmp:profile-mib-component-expanded']"
        )
        mcomponent = driver.find_element(By.XPATH, profile_mcomponent_xpath)
        profile_mobject_xpath = "//td[@data-test='sc4snmp:profile-mib-object_expanded']"
        mobject = driver.find_element(By.XPATH, profile_mobject_xpath)
        profile_mindex_xpath = "//td[@data-test='sc4snmp:profile-mib-index-expanded']"
        mindex = driver.find_element(By.XPATH, profile_mindex_xpath)
        varbind = {
            "mcomponent": mcomponent.text,
            "mobject": mobject.text,
            "mindex": int(mindex.text),
        }
        return varbind

    def clear_profiles(self):
        logger.info("remove all profiles")
        profile_delete_btn_xpath = "//button[@data-test='sc4snmp:profile-row-delete']"
        delete_btns = driver.find_elements(By.XPATH, profile_delete_btn_xpath)
        logger.info("Need to remove %s items", len(delete_btns))
        while len(delete_btns) > 0:
            previous_count = len(delete_btns)
            helper.safe_click(driver, profile_delete_btn_xpath)
            self._confirm_delete_profile()
            self.close_profile_delete_popup()
            WebDriverWait(driver, 30).until(
                lambda current_driver: len(
                    current_driver.find_elements(By.XPATH, profile_delete_btn_xpath)
                )
                < previous_count
            )
            delete_btns = driver.find_elements(By.XPATH, profile_delete_btn_xpath)
            logger.info(" %s more items for removal", len(delete_btns))
