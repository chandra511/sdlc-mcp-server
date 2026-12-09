// Order business rules. Created once by SDLC Forge; this file is yours (it is never overwritten).
// Override the hooks of CrudService (validateCreate, validateUpdate, afterCreate, beforeDelete) or
// ownership() to change who may see the records.
import { OrderMeta } from "../models/order.js";
import { CrudService, type CurrentUser } from "./base.js";

export class OrderService extends CrudService {
  constructor(user: CurrentUser | null = null) {
    super(OrderMeta, user);
  }
}
