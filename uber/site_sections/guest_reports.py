import os

from collections import defaultdict
from sqlalchemy import func, or_
from sqlalchemy.orm import subqueryload

from uber.config import c
from uber.custom_tags import time_day_local
from uber.decorators import all_renderable, csv_file, site_mappable, multifile_zipfile, xlsx_file
from uber.errors import HTTPRedirect
from uber.files import FileService
from uber.models import File, Group, GuestAutograph, GuestGroup, GuestMerch, GuestTravelPlans
from uber.utils import convert_to_absolute_url, filename_extension


@all_renderable()
class Root:
    def index(self, session, message=''):
        HTTPRedirect('../group_admin/index')

    @csv_file
    def checklist_attendees_csv(self, out, session, group_type=None):
        if group_type:
            group_type = int(group_type)
            guest_groups = session.query(GuestGroup).filter(GuestGroup.group_type == group_type)
            header_row = ['ID', 'Group Name', 'Group Leader?', 'Badge Type', 'Full Name', 'Email']
        else:
            guest_groups = session.query(GuestGroup)
            header_row = ['ID', 'Checklist Type', 'Group Name', 'Group Leader?', 'Badge Type', 'Full Name', 'Email']

        out.writerow(header_row)

        for guest in [g for g in guest_groups.all() if session.admin_can_see_guest_group(g)]:
            if guest.group:
                for attendee in guest.group.attendees:
                    if not attendee.is_unassigned:
                        row = [attendee.id]
                        if not group_type:
                            row.append(guest.group_type_label)
                        row.extend([guest.group.name, attendee == guest.group.leader, attendee.badge_type_label,
                                    attendee.full_name, attendee.email])
                        out.writerow(row)

    @csv_file
    def checklist_status_csv(self, out, session, group_type=None):
        if group_type:
            group_type = int(group_type)
            guest_groups = session.query(GuestGroup).filter(GuestGroup.group_type == group_type)
            checklist_items = GuestGroup(group_type=group_type).sorted_checklist_items
        else:
            guest_groups = session.query(GuestGroup)
            checklist_items = GuestGroup(group_type=c.GUEST).sorted_checklist_items

        header_row = ['Group', 'Group Leader', 'Email']
        for item in checklist_items:
            checklist_item = item[1] if group_type == c.MIVS else item
            header_row.append(checklist_item.get('header', checklist_item.get('name')).replace('_',' ').title())
        out.writerow(header_row)

        for guest in [g for g in guest_groups.all() if session.admin_can_see_guest_group(g)]:
            row = [guest.group.name, guest.group.leader.full_name if guest.group.leader else 'None', guest.email or '']
            for item in checklist_items:
                row.append((getattr(guest.group.studio, item[0] + '_status') if group_type == c.MIVS \
                           else getattr(guest, item['name'] + '_status')) or 'Not Completed')
            out.writerow(row)

    @csv_file
    def checklist_info_csv(self, out, session, group_type=None):
        out.writerow([
            'Guest Type', 'Group Name', 'Primary Contact Email',
            'PoC Cellphone', 'Performer Count',
            'Bringing Vehicle', 'Vehicle Info',
            'Arrival Time', 'Bio',
            'Website', 'Facebook',
            'Twitter', 'Instagram', 'Twitch', 'Bandcamp', 'Discord', 'Other Social Media', 'Bio Pic', 'Bio Pic Link',
            '# Panel Applications',
            '# of Autograph Sessions', 'Autograph Session Length (Minutes)',
            'Wants RI Meet & Greet', 'Meet & Greet Length (Minutes)',
            'Completed Payment Info', 'Stage Plot',
            'Selling Merchandise',
            'Charity Answer', 'Charity Donation',
            'Travel Mode(s)', 'Travel Mode(s) Text', 'Travel Details',
            'Needs Rehearsal?',
        ])
        guest_groups = session.query(GuestGroup)
        if group_type:
            guest_groups = guest_groups.filter(GuestGroup.group_type == int(group_type))

        for guest in [g for g in guest_groups.all() if session.admin_can_see_guest_group(g)]:
            absolute_pic_url, pic_filename, absolute_stageplot_url = '', '', ''
            if guest.bio:
                bio_pic_file = FileService.get_existing_files(session, guest.bio, and_flags=['bio_pic'])
                if bio_pic_file:
                    absolute_pic_url = convert_to_absolute_url(bio_pic_file.url)
                    pic_filename = bio_pic_file.filename
            if guest.stage_plot:
                stage_plot_file = FileService.get_existing_files(session, guest.stage_plot)
                if stage_plot_file:
                    absolute_stageplot_url = convert_to_absolute_url(stage_plot_file.url)
            num_panels = 0 if not guest.group or not guest.group.leader or not guest.group.leader.submitted_panels \
                else len(guest.group.leader.submitted_panels)

            out.writerow([
                guest.group_type_label, guest.group.name, guest.email or '',
                getattr(guest.info, 'poc_phone', ''), getattr(guest.info, 'performer_count', ''),
                getattr(guest.info, 'bringing_vehicle', ''), getattr(guest.info, 'vehicle_info', ''),
                getattr(guest.info, 'arrival_time', ''), getattr(guest.bio, 'desc', ''),
                getattr(guest.bio, 'website', ''), getattr(guest.bio, 'facebook', ''),
                getattr(guest.bio, 'twitter', ''), getattr(guest.bio, 'instagram', ''),
                getattr(guest.bio, 'twitch', ''), getattr(guest.bio, 'bandcamp', ''),
                getattr(guest.bio, 'discord', ''), getattr(guest.bio, 'other_social_media', ''),
                pic_filename, absolute_pic_url, num_panels,
                getattr(guest.autograph, 'num', ''), getattr(guest.autograph, 'length', ''),
                getattr(guest.autograph, 'rock_island_autographs', ''), getattr(guest.autograph,
                                                                                'rock_island_length', ''),
                getattr(guest.taxes, 'w9_sent', ''), absolute_stageplot_url,
                getattr(guest.merch, 'selling_merch_label', ''),
                getattr(guest.charity, 'donating_label', ''), getattr(guest.charity, 'desc', ''),
                ' / '.join(getattr(guest.travel_plans, 'modes_labels', '')), getattr(guest.travel_plans,
                                                                                     'modes_text', ''),
                getattr(guest.travel_plans, 'details', ''), guest.rehearsal_status or 'N/A',
            ])

    @csv_file
    def detailed_travel_info_csv(self, out, session, group_type=None):
        out.writerow(['Guest Type', 'Group Name', 'Travel Mode', 'Travel Mode Text', 'Traveller', 'Companions',
                      'Luggage Needs', 'Contact Email', 'Contact Phone', 'Arrival Time',
                      'Arrival Details', 'Departure Time', 'Departure Details', 'Extra Details'])
        travel_plans = session.query(GuestTravelPlans).join(GuestTravelPlans.guest)
        if group_type:
            travel_plans = travel_plans.filter(GuestGroup.group_type == int(group_type))

        for travel_plan in [plan for plan in travel_plans.all() if session.admin_can_see_guest_group(plan.guest)]:
            for plan in travel_plan.detailed_travel_plans:
                content_row = [travel_plan.guest.group_type_label, travel_plan.guest.group.name]
                content_row.extend([plan.mode_label, plan.mode_text, plan.traveller, plan.companions,
                                    plan.luggage_needs, plan.contact_email, plan.contact_phone,
                                    time_day_local(plan.arrival_time), plan.arrival_details,
                                    time_day_local(plan.departure_time), plan.departure_details,
                                    plan.extra_details])
                out.writerow(content_row)
    
    @csv_file
    def panel_info_csv(self, out, session, group_type=None):
        out.writerow(['Guest', 'App Status', 'Name', 'Description', 'Schedule Description', 'Length',
                      'Department', 'Type of Panel', 'Location', 'Date/Time'])
        guest_groups = session.query(GuestGroup)
        if group_type:
            guest_groups = guest_groups.filter(GuestGroup.group_type == int(group_type))

        for guest in [g for g in guest_groups if session.admin_can_see_guest_group(g)]:
            if guest.group and guest.group.leader:
                for app in guest.group.leader.submitted_panels:
                    out.writerow([
                        guest.group.name, app.status_label,
                        getattr(app.event, 'name', app.name),
                        getattr(app.event, 'description', app.description),
                        getattr(app.event, 'public_description', app.public_description),
                        f"{app.event.duration} minutes" if app.event else f"{app.length_label} (expected)",
                        app.department_label,
                        app.other_presentation if app.presentation == c.OTHER else app.presentation_label,
                        getattr(app.event, 'location_name', '(not scheduled)'),
                        app.event.timespan() if app.event else '(not scheduled)',
                    ])


    @site_mappable
    def rock_island(self, session, message='', only_empty=None, group_type=None, id=None, **params):
        guest_groups = session.query(GuestGroup).options(
            subqueryload(GuestGroup.group)).options(subqueryload(GuestGroup.merch))
        if id:
            guest_groups = [guest_groups.get(id)]
        else:
            if group_type:
                guest_groups = guest_groups.filter(GuestGroup.group_type == int(group_type))
            if only_empty:
                empty_filter = [GuestMerch.inventory == '{}']
            else:
                empty_filter = []
            guest_groups = guest_groups.filter(
                GuestGroup.id == GuestMerch.guest_id,
                GuestMerch.selling_merch == c.ROCK_ISLAND,
                GuestGroup.group_id == Group.id).filter(
                *empty_filter).order_by(func.lower(Group.name)).all()
        
        guest_tracks = defaultdict(list)
        tracks = session.query(File).filter(File.fk_model == 'GuestGroup')
        for track in tracks:
            guest_tracks[track.fk_id].append(track.html_link)

        return {
            'guest_groups': [guest for guest in guest_groups if session.admin_can_see_guest_group(guest)],
            'guest_tracks': guest_tracks,
            'only_empty': only_empty
        }
    
    @site_mappable(download=True)
    @xlsx_file
    def rock_island_square_xlsx(self, out, session, group_type=None, id=None, **params):
        island_name = 'MAGFest Indie Item Shoppe' if group_type == c.MIVS else 'MAGFest Rock Island'
        header_row = [
            'Reference Handle', 'Token', 'Item Name', 'Customer-facing Name', 'Variation Name',
            'Unit and Precision', 'SKU', 'Description', 'Categories', 'Reporting Category',
            'SEO Title', 'SEO Description', 'Permalink', 'GTIN', 'Square Online Item Visibility', 'Item Type',
            'Weight (lb)', 'Social Media Link Title', 'Social Media Link Description',
            'Shipping Enabled', 'Self-serve Ordering Enabled', 'Delivery Enabled', 'Pickup Enabled', 'Price',
            'Online Sale Price', 'Archived', 'Sellable', 'Contains Alcohol', 'Stockable', 'Skip Detail Screen in POS',
            'Option Name 1', 'Option Value 1', f'Current Quantity {island_name}', f'New Quantity {island_name}',
            f'Stock Alert Enabled {island_name}', f'Stock Alert Count {island_name}', 'Tax - Sales Tax (6%)'
            ]
        
        guest_groups = session.query(GuestGroup).options(
            subqueryload(GuestGroup.group)).options(subqueryload(GuestGroup.merch))
        
        if id:
            guest_groups = [guest_groups.get(id)]
        else:
            if group_type:
                guest_groups = guest_groups.filter(GuestGroup.group_type == int(group_type))
            guest_groups = guest_groups.filter(
                GuestGroup.id == GuestMerch.guest_id,
                GuestMerch.selling_merch == c.ROCK_ISLAND,
                GuestGroup.group_id == Group.id).order_by(
                func.lower(Group.name)).all()
        
        rows = []
        item_type_square_name = {
            c.PHYSICAL_GAME: "GAME",
            c.GAME_CODE: "GAME CODE",
            c.CD: "CD",
            c.VINYL: "VINYL",
            c.CASSETTE: "CASSETTE",
            c.USB: "USB",
            c.KEYCHAIN: "KEYCHAIN",
            c.BAG: "BAG",
            c.TSHIRT: "APPAREL",
            c.APPAREL: "APPAREL",
            c.PIN: "PIN",
            c.STICKER: "STICKER",
            c.POSTER: "POSTER",
            c.BUTTON: "BUTTON",
            c.PATCH: "PATCH",
            c.MISCELLANEOUS: "MISC",
        }

        def _inventory_sort_key(item):
            return ' '.join([
                c.MERCH_TYPES[int(item['type'])],
                item['name']
            ])

        def _generate_row(item, guest, variation_name='Regular'):
            item_type = int(item['type'])
            item_name = f'{item['name']} T-shirt' if item_type == c.TSHIRT else item['name']
            item_name = f'{item_type_square_name.get(item_type, c.MERCH_TYPES[item_type].upper())} {item_name} {guest.group.name}'

            return [
                '', '', item_name, '', variation_name, '', '', '', guest.group.name, guest.group.name,
                '', '', '', '', 'unavailable', 'Physical good', '', '', '', 'N', 'N', 'N', 'N', '{:.2f}'.format(float(item['price'])),
                '', 'N', '', 'N', '', 'N', '', '', '', '', 'Y', '1', 'Y'
            ]

        for guest in guest_groups:
            for item in sorted(guest.merch.inventory.values(), key=_inventory_sort_key):
                merch_type = int(item['type'])
                if merch_type in (c.TSHIRT, c.APPAREL):
                    for line_item in guest.merch.line_items(item):
                        rows.append(_generate_row(item, guest, guest.merch.line_item_to_string(item, line_item)))
                elif merch_type == c.POSTER:
                    rows.append(_generate_row(item, guest, item.get('dimensions','')))
                else:
                    rows.append(_generate_row(item, guest))
        out.writerows(header_row, rows)

    @site_mappable(download=True)
    @csv_file
    def rock_island_csv(self, out, session, group_type=None, id=None, **params):
        out.writerow([
            'Group Name', 'Inventory Type', 'Inventory Name', 'Price', 'Quantity', 'Promo Picture URL',
        ])
        guest_groups = session.query(GuestGroup).options(
            subqueryload(GuestGroup.group)).options(subqueryload(GuestGroup.merch))
        if id:
            guest_groups = [guest_groups.get(id)]
        else:
            if group_type:
                guest_groups = guest_groups.filter(GuestGroup.group_type == int(group_type))
            guest_groups = guest_groups.filter(
                GuestGroup.id == GuestMerch.guest_id,
                GuestMerch.selling_merch == c.ROCK_ISLAND,
                GuestGroup.group_id == Group.id).order_by(
                func.lower(Group.name)).all()

        def _inventory_sort_key(item):
            return ' '.join([
                c.MERCH_TYPES[int(item['type'])],
                item['name'],
                item['price']
            ])

        for guest in guest_groups:
            for item in sorted(guest.merch.inventory.values(), key=_inventory_sort_key):
                merch_type = int(item['type'])
                if merch_type in (c.TSHIRT, c.APPAREL):
                    for line_item in guest.merch.line_items(item):
                        out.writerow([
                            guest.group.name,
                            c.MERCH_TYPES[merch_type],
                            '{} - {}'.format(item['name'], guest.merch.line_item_to_string(item, line_item)),
                            '${:.2f}'.format(float(item['price'])),
                            item[line_item],
                            convert_to_absolute_url(guest.merch.inventory_url(item['id'], 'image'))
                        ])
                else:
                    item_extras = f"{item['name']} {item.get('dimensions','')}".strip() if merch_type == c.POSTER else item['name']
                    out.writerow([
                        guest.group.name,
                        c.MERCH_TYPES[merch_type],
                        item_extras,
                        '${:.2f}'.format(float(item['price'])),
                        guest.merch.total_quantity(item),
                        convert_to_absolute_url(guest.merch.inventory_url(item['id'], 'image')),
                    ])

    @multifile_zipfile
    def rock_island_image_zip(self, zip_file, session, group_type=None, id=None, **params):
        guest_groups = session.query(GuestGroup).options(
            subqueryload(GuestGroup.group)).options(subqueryload(GuestGroup.merch))
        if id:
            guest_groups = [guest_groups.get(id)]
        else:
            if group_type:
                guest_groups = guest_groups.filter(GuestGroup.group_type == int(group_type))
            guest_groups = guest_groups.filter(
                GuestGroup.id == GuestMerch.guest_id,
                GuestMerch.selling_merch == c.ROCK_ISLAND,
                GuestGroup.group_id == Group.id).order_by(
                func.lower(Group.name)).all()
            
        def _inventory_sort_key(item):
            return ' '.join([
                c.MERCH_TYPES[int(item['type'])],
                item['name']
            ])

        for guest in guest_groups:
            for item in sorted(guest.merch.inventory.values(), key=_inventory_sort_key):
                filename = item.get('image_filename')
                content_type = item.get('image_content_type')
                filepath = guest.merch.inventory_path(filename)
                if filename and content_type and os.path.exists(filepath):
                    extension = filename_extension(item.get('image_download_filename', filename))
                    normalized_name = item.get('name', '???').strip().lower()
                    normalized_name = ''.join(s for s in normalized_name if s.isalnum() or s == ' ')

                    download_filename = f"{guest.normalized_group_name}_{' '.join(normalized_name.split()).replace(' ', '_')}.{extension}"
                    zip_file.write(filepath, download_filename)

    @csv_file
    def rock_island_info_csv(self, out, session, group_type=None):
        guest_groups = session.query(GuestGroup)
        
        if group_type:
            guest_groups = guest_groups.filter(GuestGroup.group_type == int(group_type))
        
        guest_groups = guest_groups.options(
            subqueryload(GuestGroup.group)).options(
                subqueryload(GuestGroup.merch)).filter(
                    GuestGroup.id == GuestMerch.guest_id,
                    GuestMerch.selling_merch == c.ROCK_ISLAND,
                    GuestGroup.group_id == Group.id).order_by(
                        func.lower(Group.name)).all()

        out.writerow(['Group Name', 'PoC Name', 'PoC Phone #', 'PoC Email', 'PoC Address 1', 'PoC Address 2',
                      'PoC City', 'PoC Region', 'PoC ZipCode', 'PoC Country', 'Meet N Greet', 'Delivery Method',
                      'Preferred Payout Method', 'Payout Info', 'Trusted Handlers', 'Check-In', 'Check-Out',
                      'Arrival/Departure Plans'])

        def attr_or_not_set(guest_merch, attr):
            if guest_merch.full_name:
                return getattr(guest_merch, attr, '')
            else:
                return "Not Set"

        for guest in guest_groups:
            if guest.group_type == c.MIVS:
                meet_greet = "N/A"
            elif not guest.autograph:
                meet_greet = "Not Selected"
            else:
                meet_greet = "Yes" if guest.autograph.rock_island_autographs else "No"
            
            if guest.merch.payout_method == c.PAYPAL:
                payout_info = guest.merch.paypal_email
            elif guest.merch.payout_method == c.CHECK:
                payout_info = guest.merch.check_payable
            else:
                payout_info = "N/A"

            if guest.merch.handlers:
                trusted_handlers = [
                    f"{handler.get('first_name', '').strip()} {handler.get('last_name', '').strip()}".strip()
                    for handler in guest.merch.handlers]
            else:
                trusted_handlers = ["None"]

            out.writerow([guest.group.name, attr_or_not_set(guest.merch, 'full_name'),
                          attr_or_not_set(guest.merch, 'phone'), attr_or_not_set(guest.merch, 'email'),
                          attr_or_not_set(guest.merch, 'poc_address1'), attr_or_not_set(guest.merch, 'poc_address2'),
                          attr_or_not_set(guest.merch, 'poc_city'), attr_or_not_set(guest.merch, 'poc_region'),
                          attr_or_not_set(guest.merch, 'poc_zip_code'), attr_or_not_set(guest.merch, 'poc_country'),
                          meet_greet, guest.merch.delivery_method_label, guest.merch.payout_method_label, payout_info,
                          ', '.join(trusted_handlers), attr_or_not_set(guest.merch, 'checkin_time_label'),
                          attr_or_not_set(guest.merch, 'checkout_time_label'), attr_or_not_set(guest.merch, 'arrival_plans')
                          ])

    @csv_file
    def autograph_requests(self, out, session, group_type=None):
        out.writerow([
            'Group Name', '# of Sessions', 'Session Length (Minutes)', 'Wants RI Meet & Greet',
            'Meet & Greet Length (Minutes)'
        ])

        autograph_sessions = session.query(GuestAutograph).join(GuestTravelPlans.guest)
        if group_type:
            autograph_sessions = autograph_sessions.filter(GuestGroup.group_type == int(group_type))
        autograph_sessions = autograph_sessions.filter(or_(GuestAutograph.num > 0,
                                                           GuestAutograph.rock_island_autographs == True))  # noqa: E712
        for request in autograph_sessions:
            out.writerow([request.guest.group.name,
                          request.num,
                          request.length,
                          request.rock_island_autographs,
                          request.rock_island_length])
