# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import inspect

import frappe
from frappe.utils import add_months, nowdate

from erpnext.projects.doctype.timesheet.test_timesheet import make_timesheet, update_activity_type
from erpnext.setup.doctype.employee.test_employee import make_employee

from hrms.payroll.doctype.salary_slip.salary_slip import make_salary_slip_from_timesheet
from hrms.payroll.doctype.salary_structure.salary_structure import make_salary_slip
from hrms.payroll.doctype.salary_structure.test_salary_structure import (
	create_salary_structure_assignment,
	make_salary_structure,
)
from hrms.tests.utils import HRMSTestSuite

COMPANY = "_Test Company"
ACTIVITY = "_Test Activity Type"


def make_component(name, abbr):
	if not frappe.db.exists("Salary Component", name):
		frappe.get_doc(
			{
				"doctype": "Salary Component",
				"salary_component": name,
				"salary_component_abbr": abbr,
				"type": "Earning",
				"depends_on_payment_days": 0,
			}
		).insert()
	return name


def row(component, abbr, **values):
	return {"salary_component": component, "abbr": abbr, "depends_on_payment_days": 0, **values}


def make_project(name):
	existing = frappe.db.get_value("Project", {"project_name": name})
	if existing:
		return existing
	return frappe.get_doc({"doctype": "Project", "project_name": name, "company": COMPANY}).insert().name


def set_variables(employee, salary_structure, rows):
	frappe.db.delete("Employee Salary Variables", {"employee": employee})
	return frappe.get_doc(
		{
			"doctype": "Employee Salary Variables",
			"employee": employee,
			"salary_structure": salary_structure,
			"component_variables": rows,
		}
	).insert()


def timesheet_for(employee, project, activity_type):
	"""A submitted 2-hour timesheet in the company currency, whatever the site's default currency."""
	company_currency = frappe.get_cached_value("Company", COMPANY, "default_currency")
	site_currency = frappe.defaults.get_global_default("currency")
	# activity costs are kept in the site currency and converted to the timesheet's
	if site_currency and site_currency != company_currency:
		filters = {"from_currency": site_currency, "to_currency": company_currency, "date": nowdate()}
		if not frappe.db.exists("Currency Exchange", filters):
			frappe.get_doc({"doctype": "Currency Exchange", "exchange_rate": 1, **filters}).insert()

	kwargs = {}
	if "timesheet_currency" in inspect.signature(make_timesheet).parameters:
		kwargs["timesheet_currency"] = company_currency
	return make_timesheet(employee, simulate=True, project=project, activity_type=activity_type, **kwargs)


def project_variable(project, rate):
	return {
		"salary_component": "ESV Project Pay",
		"derived_from": "Project Timesheet",
		"project": project,
		"activity": ACTIVITY,
		"hourly_rate": rate,
	}


class TestEmployeeSalaryVariables(HRMSTestSuite):
	def setUp(self):
		make_component("ESV Basic", "ESVB")
		make_component("ESV Allowance", "ESVA")
		make_component("ESV Linked", "ESVL")
		make_component("ESV Project Pay", "ESVP")
		update_activity_type(ACTIVITY)

	def make_fixed_structure(self, employee, name="ESV Fixed Structure"):
		return make_salary_structure(
			name,
			"Monthly",
			employee=employee,
			company=COMPANY,
			currency="INR",
			earnings=[
				row("ESV Basic", "ESVB", amount=1000),
				row("ESV Allowance", "ESVA", amount_based_on_employee_variable=1),
				# a formula on a variable component: evaluated after the variable is known
				row("ESV Linked", "ESVL", amount_based_on_formula=1, formula="ESVA * 0.1 + 10"),
			],
			deductions=[],
		)

	def make_timesheet_structure(self, employee, single_component=False):
		name = "ESV Timesheet Structure" + (" Single" if single_component else "")
		ss = make_salary_structure(
			name,
			"Monthly",
			company=COMPANY,
			currency="INR",
			dont_submit=True,
			earnings=[
				row("ESV Basic", "ESVB", amount=1000),
				row("ESV Project Pay", "ESVP", amount_based_on_employee_variable=1),
			],
			deductions=[],
		)
		ss.salary_slip_based_on_timesheet = 1
		ss.use_employee_variables_for_timesheet = 1
		if single_component:
			ss.use_single_salary_component_for_timesheet = 1
			ss.salary_component = "ESV Project Pay"
		ss.save()
		ss.submit()

		frappe.db.set_value("Employee", employee, "date_of_joining", add_months(nowdate(), -5))
		create_salary_structure_assignment(employee, ss.name, company=COMPANY, currency="INR")
		return ss

	def amounts(self, slip, table="earnings"):
		return {d.salary_component: d.amount for d in slip.get(table)}

	# ---------- fixed amounts ----------

	def test_fixed_amount_variable_feeds_slip_and_formulas(self):
		emp = make_employee("esv_fixed@salary.com", company=COMPANY)
		ss = self.make_fixed_structure(emp)
		set_variables(
			emp,
			ss.name,
			[{"salary_component": "ESV Allowance", "derived_from": "Fixed Amount", "amount": 500}],
		)

		slip = make_salary_slip(ss.name, employee=emp)
		amounts = self.amounts(slip)

		self.assertEqual(amounts["ESV Basic"], 1000)
		self.assertEqual(amounts["ESV Allowance"], 500)
		self.assertEqual(amounts["ESV Linked"], 60)

		# the full-cycle default (used for tax projection) also sees the variable amount,
		# not the assignment's precomputed value where variables count as 0 (that would be 10)
		linked = next(d for d in slip.earnings if d.salary_component == "ESV Linked")
		self.assertEqual(linked.default_amount, 60)
		allowance = next(d for d in slip.earnings if d.salary_component == "ESV Allowance")
		self.assertTrue(allowance.amount_based_on_employee_variable)

	def test_missing_variable_amount_is_an_error(self):
		emp = make_employee("esv_missing@salary.com", company=COMPANY)
		ss = self.make_fixed_structure(emp, name="ESV Fixed Structure Missing")
		frappe.db.delete("Employee Salary Variables", {"employee": emp})

		with self.assertRaisesRegex(frappe.ValidationError, "No variable amount defined"):
			make_salary_slip(ss.name, employee=emp)

	# ---------- structure and variables validation ----------

	def test_variable_component_cannot_have_formula_or_amount(self):
		for values, message in (
			({"amount_based_on_formula": 1, "formula": "ESVB * 2"}, "cannot use formulas"),
			({"amount": 100}, "cannot have fixed amounts"),
		):
			with self.assertRaisesRegex(frappe.ValidationError, message):
				make_salary_structure(
					"ESV Invalid Structure",
					"Monthly",
					company=COMPANY,
					currency="INR",
					dont_submit=True,
					earnings=[row("ESV Allowance", "ESVA", amount_based_on_employee_variable=1, **values)],
					deductions=[],
				)

	def test_variables_only_accept_variable_components_of_the_structure(self):
		emp = make_employee("esv_validate@salary.com", company=COMPANY)
		ss = self.make_fixed_structure(emp, name="ESV Fixed Structure Validate")

		with self.assertRaisesRegex(frappe.ValidationError, "not configured as an employee variable"):
			set_variables(
				emp,
				ss.name,
				[{"salary_component": "ESV Basic", "derived_from": "Fixed Amount", "amount": 1}],
			)

		with self.assertRaisesRegex(frappe.ValidationError, "does not exist in Salary Structure"):
			set_variables(
				emp,
				ss.name,
				[{"salary_component": "ESV Project Pay", "derived_from": "Fixed Amount", "amount": 1}],
			)

	# ---------- timesheet based ----------

	def test_project_timesheet_variable_per_component(self):
		emp = make_employee("esv_timesheet@salary.com", company=COMPANY)
		project = make_project("ESV Project A")
		ss = self.make_timesheet_structure(emp)
		set_variables(emp, ss.name, [project_variable(project, 30)])

		timesheet = timesheet_for(emp, project=project, activity_type=ACTIVITY)
		slip = make_salary_slip_from_timesheet(timesheet.name)
		amounts = self.amounts(slip)

		hours = sum(d.working_hours for d in slip.timesheets)
		self.assertEqual(amounts["ESV Project Pay"], hours * 30)
		self.assertEqual(amounts["ESV Basic"], 1000)
		self.assertEqual(slip.total_working_hours, hours)
		self.assertEqual(slip.hour_rate, 30)

	def test_project_timesheet_variables_in_single_component(self):
		emp = make_employee("esv_timesheet_single@salary.com", company=COMPANY)
		project_a = make_project("ESV Project A")
		project_b = make_project("ESV Project B")
		project_c = make_project("ESV Project C")
		ss = self.make_timesheet_structure(emp, single_component=True)
		set_variables(emp, ss.name, [project_variable(project_a, 30), project_variable(project_b, 40)])

		timesheet_for(emp, project=project_a, activity_type=ACTIVITY)
		timesheet = timesheet_for(emp, project=project_b, activity_type=ACTIVITY)
		slip = make_salary_slip_from_timesheet(timesheet.name)

		# 2 hours on each project, each at its own rate, in one component
		self.assertEqual(self.amounts(slip)["ESV Project Pay"], 2 * 30 + 2 * 40)
		self.assertEqual(slip.total_working_hours, 4)
		self.assertEqual(slip.hour_rate, 35)

		# hours on a project without a rate are an error, not silently unpaid
		timesheet = timesheet_for(emp, project=project_c, activity_type=ACTIVITY)
		with self.assertRaisesRegex(frappe.ValidationError, "Hourly rates not defined"):
			make_salary_slip_from_timesheet(timesheet.name)
